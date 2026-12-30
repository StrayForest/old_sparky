"""Quarantine the single Playwright marker bound to deploy 52717976876/1."""

from __future__ import annotations

from contextlib import ExitStack
import ctypes
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from types import ModuleType


CURRENT = "f8eedbd95c4807eda83e13f25cec26b3b0b6754b"
PREVIOUS = "8c6dae45dcd00374552e821f1026824141f77a09"
PROVIDER = "9eff2ad90050888577625555c95440a3f310eed9"
RELEASES = {
    "current": (CURRENT, "gha-52642119062-1-f8eedbd95c48",
                "f9378d53c60bf8024e0946597d2224932d16f62360a1da14145a06ce05bf7a61"),
    "previous": (PREVIOUS, "gha-52633773472-1-8c6dae45dcd0",
                 "c0a878fdf8c1708286658e3fe8012899c9508fffaf58faa6a8af9da7e70744f7"),
}
ACTIVE_MANIFEST_SHA = "a787404ca850c86dbf7c8f6bb8689a35a0db3886e028862701e9f3969943b2ce"
RUNTIME_SHA = "1832525c2ae98adade9a22abc120d9a96569ba098231e163d5fa0f3a8fa6f19d"
PROVIDER_RUNTIME_SHA = "920db5d7433fd7e3cee0fee166b8302e4886aca00132da6c65621acb4fc95fe5"
ENGINE_SHA = "328ea6ad1b912682e475faaf1070ad64558df089cca81d3fc4c8c6db7da0cc02"
TREE_SHA = {
    PREVIOUS: "217410ff40de74e42dbf6fb170fbbe942bb8d72f6595390a110b93427ec06d30",
    PROVIDER: "d206b858074f5ad7c86d837acd4c77d97828e10db5181f70c9f838b8ac2d71ee",
}
LIVEQA = Path("/root/.oldsparky/liveqa")
TOOLS = LIVEQA / "releases" / CURRENT / "platform/tools"
PRIVATE = LIVEQA.parent / "provider-recovery-tools"
MARKER = "provider-runtime/browsers/chromium_headless_shell-1228/DEPENDENCIES_VALIDATED"
MARKER_NS = 1798619418958945910
QUARANTINE = "52717976876-1.DEPENDENCIES_VALIDATED"
INSTALLER_SHA = "8c0cc312606a0ae71e12895b2d4ae174854d0f905917dc1be8c56a1e95de9225"
GUARD_SHA = "2760e13f975b7e06b3c12a100dcf4b84b429e782cb95df6bf515d79f1521b85c"
LOCK_SHA = "2a3f47c2c49a19b4f44d92d9de21284fc1ef5694ada74fac807bc24d67694f7c"


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("provider marker recovery refused")


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _source(path: Path, mode: int) -> bytes:
    for parent in reversed(path.parents):
        info = parent.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == info.st_gid == 0
                 and not info.st_mode & 0o7022)
    info = path.lstat()
    _require(info.st_uid == info.st_gid == 0 and info.st_nlink == 1
             and info.st_mode == stat.S_IFREG | mode and 0 < info.st_size <= 1024**2)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        _require(_identity(os.fstat(fd)) == _identity(info))
        raw = stream.read(info.st_size + 1)
        _require(len(raw) == info.st_size and _identity(os.fstat(fd)) == _identity(info))
        _require(_identity(path.lstat()) == _identity(info))
        return raw


def _load(name: str, expected: str) -> ModuleType:
    path = TOOLS / f"{name}.py"
    raw = _source(path, 0o444)
    _require(hashlib.sha256(raw).hexdigest() == expected)
    module = ModuleType(name)
    module.__file__ = str(path)
    exec(compile(raw, str(path), "exec", dont_inherit=True), module.__dict__)
    return module


def _idle(installer: ModuleType, guard: ModuleType, lock_fd: int) -> None:
    installer._require_release_lock()
    _require(_identity(os.fstat(lock_fd)) == _identity(guard.MACHINE_LOCK_PATH.lstat()))
    shared = installer.APP_DIR / "shared"
    installer._directory(shared)
    for name in (".release-operation.json", ".release-quiesce.json", ".release-systemd-state.json"):
        _require(installer._path_is_truly_absent(shared / name))
    bundle = installer.CSP_LIVE_QA_BUNDLE_PATH
    guard._validate_root_secret_parent(bundle)
    _require(installer._regular(bundle, mode=0o600, maximum=64 * 1024).st_size > 0)
    guard.assert_no_recovery_state(bundle, include_manual=True)
    guard._assert_runtime_unit_collected()  # Includes idle UID and cgroup.


def _reject_mounts() -> None:
    # st_dev alone cannot detect a bind mount on the same filesystem.
    for row in Path("/proc/self/mountinfo").read_bytes().splitlines():
        target = Path(os.fsdecode(row.split()[4]))
        _require(not target.is_relative_to(LIVEQA.parent))


def _references(installer: ModuleType) -> tuple:
    _reject_mounts()
    app = installer.APP_DIR
    installer._trusted_chain(app)
    installer._directory(LIVEQA, mode=0o700)
    installer._directory(installer.PAYLOAD_ROOT, mode=0o755)
    installer._directory(PRIVATE, mode=0o700)
    paths = [installer.ACTIVE_POINTER, installer.ACTIVE_MANIFEST,
             installer.CSP_LIVE_QA_BUNDLE_PATH, Path(__file__)]
    for name, (source, slug, expected) in RELEASES.items():
        pointer = app / name
        release = app / "releases" / slug
        info = pointer.lstat()
        _require(stat.S_ISLNK(info.st_mode) and info.st_uid == info.st_gid == 0
                 and info.st_nlink == 1 and os.readlink(pointer) in
                 (str(release), f"releases/{slug}"))
        _require(installer._safe_release(app, release) == (release, source, slug))
        receipt = release / "RELEASE.json"
        installer._regular(receipt, mode=0o444)
        _require(installer._digest_regular(receipt) == expected)
        paths.extend((pointer, release, receipt))
    _require(installer._protected_shas(app) == {CURRENT, PREVIOUS, PROVIDER})
    for source in (CURRENT, PREVIOUS, PROVIDER):
        root = installer.PAYLOAD_ROOT / source
        installer._directory(root, mode=0o555)
        paths.extend((root, root / "runtime-provider.json", root / "runtime/runtime-manifest.json"))
    return tuple(_identity(path.lstat()) for path in paths)


def _inventory(installer: ModuleType, *, moved: bool) -> tuple:
    """Keep immutable modes and identities stable, except the marker parent times."""
    records = []
    for source in (CURRENT, PREVIOUS, PROVIDER):
        root = installer.PAYLOAD_ROOT / source
        device = root.lstat().st_dev
        pending = [root]
        while pending:
            for path in sorted(pending.pop().iterdir()):
                info = path.lstat()
                relative = str(path.relative_to(root))
                _require(info.st_uid == info.st_gid == 0 and info.st_dev == device)
                if source == PROVIDER and relative == MARKER:
                    _require(not moved)
                    continue
                if stat.S_ISDIR(info.st_mode):
                    _require(stat.S_IMODE(info.st_mode) == 0o555)
                    pending.append(path)
                elif not stat.S_ISLNK(info.st_mode):
                    sandbox = f"provider-runtime/{installer.RUNTIME_SANDBOX_RELATIVE}"
                    modes = {0o4755} if relative == sandbox else {0o444, 0o555}
                    _require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) in modes)
                identity = _identity(info)
                if source == PROVIDER and relative == str(Path(MARKER).parent):
                    identity = identity[:6]
                records.append((source, relative, identity))
                _require(len(records) <= installer.MAX_FILES)
    return tuple(records)


def _validate(installer: ModuleType, *, moved: bool) -> None:
    _require(installer._digest_regular(installer.ACTIVE_MANIFEST) == ACTIVE_MANIFEST_SHA)
    active = installer._read_manifest()
    _require(active["source_sha"] == CURRENT and active["release_slug"] == RELEASES["current"][1])
    installer._validate_payload(active, app_dir=installer.APP_DIR, validate_provider=moved)
    for source in (CURRENT, PREVIOUS, PROVIDER):
        root = installer.PAYLOAD_ROOT / source
        expected_runtime = PROVIDER_RUNTIME_SHA if source == PROVIDER else RUNTIME_SHA
        _require(installer._digest_regular(root / "runtime/runtime-manifest.json") == expected_runtime)
        _require(installer._digest_regular(root / "source-sha")
                 == hashlib.sha256(f"{source}\n".encode()).hexdigest())
        path = root / "runtime-provider.json"
        raw = installer._read_bounded_regular(
            path, metadata=installer._regular(path), mode=0o444,
            maximum=installer.MAX_RUNTIME_MANIFEST_BYTES,
        )
        provider = json.loads(raw, object_pairs_hook=installer._strict_object)
        if source == CURRENT:
            _require(provider["version"] == 2 and provider["provider_sha"] == PROVIDER
                     and provider["engine_tree_sha256"] == ENGINE_SHA)
            binding = provider
            continue
        _require(provider == {**binding, "source_sha": source})
        # _tree_digest covers every directory, file and typed symlink. The
        # active installer checks the unmodified provider directly after move.
        digest, files = installer._tree_digest(
            root, allowed_links=installer._payload_link_map(root),
            ignored=frozenset({MARKER}) if source == PROVIDER and not moved else frozenset(),
        )
        _require(digest == TREE_SHA[source])
        if source == PROVIDER:
            engine = {key.removeprefix("provider-runtime/"): value for key, value in files.items()
                      if key.startswith("provider-runtime/")}
            _require(engine == {**binding["engine_files"],
                                "web/package-lock.json": binding["package_lock_sha256"]})


def _rename(src: int, name: str, dst: int, target: str) -> None:
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(src, os.fsencode(name), dst, os.fsencode(target), 1) != 0:  # RENAME_NOREPLACE
        raise OSError(ctypes.get_errno(), "rename refused")


def _recover(installer: ModuleType, guard: ModuleType, lock_fd: int, plan: str | None) -> str:
    marker = installer.PAYLOAD_ROOT / PROVIDER / MARKER
    _idle(installer, guard, lock_fd)
    refs = _references(installer)
    inventory = _inventory(installer, moved=False)
    with ExitStack() as stack:
        def opened(path: Path, flags: int) -> int:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | flags)
            stack.callback(os.close, fd)
            return fd

        src = opened(marker.parent, os.O_DIRECTORY)
        dst = opened(PRIVATE, os.O_DIRECTORY)
        original = installer._regular(marker, mode=0o644, maximum=0)
        _require(original.st_mtime_ns == original.st_ctime_ns == MARKER_NS)
        _require(original.st_dev == os.fstat(src).st_dev == os.fstat(dst).st_dev)
        file_fd = opened(marker, os.O_NONBLOCK)

        def check_location(*, moved: bool, initial: bool = False) -> None:
            for path, fd, mode in ((marker.parent, src, 0o555), (PRIVATE, dst, 0o700)):
                _require(_identity(installer._directory(path, mode=mode)) == _identity(os.fstat(fd)))
            path, other = (PRIVATE / QUARANTINE, marker) if moved else (marker, PRIVATE / QUARANTINE)
            info = installer._regular(path, mode=0o644, maximum=0)
            _require(_identity(info) == _identity(os.fstat(file_fd)))
            _require(_identity(info)[:-1] == _identity(original)[:-1])
            _require(not initial or info.st_ctime_ns == MARKER_NS)
            _require(installer._path_is_truly_absent(other))

        check_location(moved=False, initial=True)
        _validate(installer, moved=False)
        before = (refs, inventory, _identity(original), _identity(os.fstat(src)), _identity(os.fstat(dst)))
        digest = hashlib.sha256(json.dumps(before).encode()).hexdigest()
        _idle(installer, guard, lock_fd)
        _require(refs == _references(installer) and inventory == _inventory(installer, moved=False))
        check_location(moved=False, initial=True)
        if plan is None:
            return f"eligible plan_sha256={digest}"
        _require(plan == digest)
        _rename(src, marker.name, dst, QUARANTINE)
        try:
            os.fsync(src)
            os.fsync(dst)
            check_location(moved=True)
            _validate(installer, moved=True)
            _idle(installer, guard, lock_fd)
            _require(refs == _references(installer) and inventory == _inventory(installer, moved=True))
            check_location(moved=True)
        except BaseException:
            try:
                check_location(moved=True)
                _rename(dst, QUARANTINE, src, marker.name)
                os.fsync(dst)
                os.fsync(src)
                check_location(moved=False)
            except BaseException:
                return "recovery_required"
            return "rolled_back"
        return "quarantined"


def main(argv: list[str]) -> int:
    try:
        _require(os.geteuid() == 0 and sys.flags.isolated and sys.dont_write_bytecode)
        _require(argv == ["check"] or (len(argv) == 2 and argv[0] == "apply"))
        sidecar = Path(__file__)
        digest = hashlib.sha256(_source(sidecar, 0o500)).hexdigest()
        _require(sidecar == PRIVATE / f"platform_live_qa_marker_recovery-{digest}.py")
        installer = _load("platform_live_qa_runtime_install", INSTALLER_SHA)
        installer._require_release_lock()
        name = "platform_live_qa_machine_lock"
        _require(name not in sys.modules)
        lock = sys.modules[name] = _load(name, LOCK_SHA)
        try:
            guard = _load("platform_live_qa_guard", GUARD_SHA)
        finally:
            del sys.modules[name]
        fd = lock.open_machine_lock()
        try:
            status = _recover(installer, guard, fd, argv[1] if len(argv) == 2 else None)
        finally:
            os.close(fd)
    except BaseException:
        status = "refused"
    print(f"PROVIDER_MARKER deploy=52717976876/1 status={status}")
    return 0 if status == "quarantined" or status.startswith("eligible ") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
