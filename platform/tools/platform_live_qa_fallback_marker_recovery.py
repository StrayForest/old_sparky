"""Recover only the empty 4a fallback cache marker from diagnostics 53003663693/1."""

from __future__ import annotations

from contextlib import ExitStack
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from types import ModuleType


CURRENT = "a51c4186b0f26fdbf9be3986e9a6df3ff1a90441"
PREVIOUS = "b5465bfc6dfa27aef0dcde06a1916ec704c79e1b"
ACTIVE_SHA = "f4f5a1fa5f565ffe2f737e7da9a1e8a0793f3fe1db33f63265f8d6150e715aa4"
RELEASES = {
    "current": (CURRENT, "gha-52938785432-1-a51c4186b0f2",
                "cb42bb3c9f6d6a8c45aab05ad48aff18cd4863e2cf9c55ef967e3bac841adb23"),
    "previous": (PREVIOUS, "gha-52866726200-1-b5465bfc6dfa",
                 "9186aac183019a9d66a2e894e8f7bdbc72e11dd1d8a0915b68f98fd2e39b98f0"),
}
TOOLS = Path("/opt/oldsparky/platform/releases") / RELEASES["current"][1] / "tools"
SOURCES = {
    "platform_live_qa_runtime_install.py": (0o755, "8c0cc312606a0ae71e12895b2d4ae174854d0f905917dc1be8c56a1e95de9225"),
    "platform_live_qa_guard.py": (0o755, "2760e13f975b7e06b3c12a100dcf4b84b429e782cb95df6bf515d79f1521b85c"),
    "platform_live_qa_machine_lock.py": (0o644, "2a3f47c2c49a19b4f44d92d9de21284fc1ef5694ada74fac807bc24d67694f7c"),
    "platform_release_lock_exec.sh": (0o755, "dc3f4b9d85810a0526797d09431582e86f9e2ca2456a889cf6634a8be16dcc30"),
    "platform_release_lock.sh": (0o755, "48f214bcb5ecc2ce843ba8290cbf11daa001e6b2265f0b1ffed020af2f1f1307"),
}
RETAINED_LOCK = Path("/run/lock/oldsparky-retained-load-matrix.lock")
PROC = Path("/proc")
BUILD_LOCK = Path("/root/old_sparky/platform/dist/releases")
PRIVATE = Path("/root/.oldsparky/fallback-marker-53003663693-1")
QUARANTINE = "53003663693-1.DEPENDENCIES_VALIDATED"
CACHE = Path("/var/lib/oldsparky-liveqa/runtime-4a04b2dffaf0d02c2d3910e7ba28dca9b89de209")
MARKER = Path("browsers/chromium_headless_shell-1228/DEPENDENCIES_VALIDATED")
DEVICE = 2049
CACHE_INODE = 767248
CACHE_ENTRIES = 25_956  # Includes the cache root and manifest, excludes the marker.
PARENT_INODE = 1051697
MARKER_INODE = 1021954
MARKER_NS = 1798734253933577864
MANIFEST_SHA = "9afe108308d8afb21dd33e21bc1c415ce23e27c238c6a649e2d6c9dc7f7bb1e6"
WITH_MARKER_SHA = "673579361a27177375084b00e7c5822bfae7a041dc02e8e29192bc2b92b7f4e7"
TREE_SHA = "2b625977e052170e78525177778f44a5afdd1155e1e4a63b666d3effeeecfa10"
_stage = "entry"


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("fallback marker recovery refused")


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


def _trusted_bytes(name: str) -> bytes:
    mode, expected = SOURCES[name]
    raw = _source(TOOLS / name, mode)
    _require(hashlib.sha256(raw).hexdigest() == expected)
    return raw


def _load(name: str) -> ModuleType:
    module = ModuleType(name)
    module.__file__ = str(TOOLS / f"{name}.py")
    raw = _trusted_bytes(f"{name}.py")
    exec(compile(raw, module.__file__, "exec", dont_inherit=True), module.__dict__)
    return module


def _open(stack: ExitStack, path: Path, flags: int) -> int:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    stack.callback(os.close, fd)
    _require(_identity(path.lstat()) == _identity(os.fstat(fd)))
    return fd


def _locks(stack: ExitStack, installer: ModuleType, guard: ModuleType) -> dict[Path, int]:
    """Join maintenance in canonical order without creating missing locks."""
    installer._require_release_lock()
    locks = {}
    for path in (RETAINED_LOCK, BUILD_LOCK, guard.MACHINE_LOCK_PATH):
        if path == BUILD_LOCK:
            installer._trusted_chain(path)
            installer._directory(path.parent, mode=0o755)
            installer._directory(path, mode=0o755)
            fd = _open(stack, path, os.O_RDONLY | os.O_DIRECTORY)
        else:
            _require(path.parent == installer.RELEASE_LOCK_PATH.parent)
            installer._regular(path, mode=0o600, maximum=0)
            fd = _open(stack, path, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locks[path] = fd
    return locks


def _no_consumers() -> None:
    """Reject cache references outside the QA unit without reading argv or environment."""
    for process in PROC.iterdir():
        if not process.name.isdecimal() or int(process.name) == os.getpid():
            continue
        try:
            entries = [process / item for item in ("cwd", "exe", "root")]
            entries.extend((process / "fd").iterdir())
            for entry in entries:
                try:
                    _require(str(CACHE) not in os.readlink(entry))
                except (FileNotFoundError, ProcessLookupError):
                    continue  # Closed descriptor, kernel thread or exited process.
            with (process / "maps").open("rb") as stream:
                _require(all(os.fsencode(CACHE) not in row for row in stream))
        except (FileNotFoundError, ProcessLookupError):
            try:
                with (process / "status").open("rb") as stream:
                    _require(any(row.startswith(b"State:") and row.split()[1] in (b"Z", b"X")
                                 for row in stream))
            except (FileNotFoundError, ProcessLookupError):
                continue


def _require_userqa_cleanup(installer: ModuleType) -> None:
    installer._directory(installer.TRUSTED_ROOT, mode=0o700)
    for path in (installer.MAILBOX_HELPER_PATH, installer.CSP_LIVE_QA_BUNDLE_PATH):
        _require(installer._path_is_truly_absent(path))


def _idle(installer: ModuleType, guard: ModuleType, locks: dict[Path, int]) -> None:
    installer._require_release_lock()
    _require(tuple(locks) == (RETAINED_LOCK, BUILD_LOCK, guard.MACHINE_LOCK_PATH))
    for path, fd in locks.items():
        _require(_identity(path.lstat()) == _identity(os.fstat(fd)))
    shared = installer.APP_DIR / "shared"
    installer._directory(shared)
    for name in (".release-operation.json", ".release-quiesce.json", ".release-systemd-state.json"):
        _require(installer._path_is_truly_absent(shared / name))
    guard._validate_root_secret_parent(installer.CSP_LIVE_QA_BUNDLE_PATH)
    _require_userqa_cleanup(installer)
    guard.assert_no_recovery_state(installer.CSP_LIVE_QA_BUNDLE_PATH, include_manual=True)
    guard._assert_runtime_unit_collected()
    _no_consumers()
    for row in (PROC / "self/mountinfo").read_bytes().splitlines():
        target = Path(os.fsdecode(row.split()[4]))
        for root in (CACHE.parent, PRIVATE.parent, installer.APP_DIR, BUILD_LOCK):
            _require(not target.is_relative_to(root))


def _references(installer: ModuleType) -> tuple:
    installer._trusted_chain(installer.APP_DIR)
    installer._trusted_chain(PRIVATE)
    installer._directory(PRIVATE, mode=0o700)
    paths = [installer.RELEASE_LOCK_PATH, installer.ACTIVE_POINTER, installer.ACTIVE_MANIFEST, Path(__file__)]
    for name in SOURCES:
        _trusted_bytes(name)
        paths.append(TOOLS / name)
    for name, (source, slug, expected) in RELEASES.items():
        pointer = installer.APP_DIR / name
        release = installer.APP_DIR / "releases" / slug
        info = pointer.lstat()
        _require(stat.S_ISLNK(info.st_mode) and info.st_uid == info.st_gid == 0
                 and info.st_nlink == 1 and os.readlink(pointer) in
                 (str(release), f"releases/{slug}"))
        _require(installer._safe_release(installer.APP_DIR, release) == (release, source, slug))
        receipt = release / "RELEASE.json"
        installer._regular(receipt, mode=0o444)
        _require(installer._digest_regular(receipt) == expected)
        paths.extend((pointer, release, receipt))
    _require(installer._digest_regular(installer.ACTIVE_MANIFEST) == ACTIVE_SHA)
    active = installer._read_manifest()
    _require(active["source_sha"] == CURRENT and active["release_slug"] == RELEASES["current"][1])
    _require(os.readlink(installer.ACTIVE_POINTER) == f"releases/{CURRENT}")
    _require_userqa_cleanup(installer)
    installer._validate_payload(
        active, app_dir=installer.APP_DIR, allow_post_userqa_mailbox_helper_omission=True,
    )
    manifests = []
    for source in sorted(installer._protected_shas(installer.APP_DIR)):
        payload = installer.PAYLOAD_ROOT / source
        installer._directory(payload, mode=0o555)
        paths.append(payload)
        for path in (payload / "runtime-provider.json", payload / "runtime/runtime-manifest.json"):
            installer._regular(path, mode=0o444)
            paths.append(path)
            manifests.append(installer._digest_regular(path))
    return tuple(_identity(path.lstat()) for path in paths), tuple(manifests)


def _inventory(guard: ModuleType, *, moved: bool) -> str:
    """Bind all metadata except the marker and its parent's directory size and times."""
    guard._validate_runtime_cache_root(CACHE.parent)
    _require(CACHE == guard.RUNNER_CACHE_ROOT / f"runtime-{guard.LEGACY_FALLBACK_RUNTIME_COMMIT}")
    _require(CACHE.lstat().st_ino == CACHE_INODE)
    pending = [CACHE]
    digest = hashlib.sha256()
    count = 0
    while pending:
        path = pending.pop()
        relative = path.relative_to(CACHE)
        if relative == MARKER:
            _require(not moved)
            continue
        info = path.lstat()
        _require(info.st_dev == DEVICE and info.st_uid == info.st_gid == 0)
        identity = _identity(info)
        if stat.S_ISDIR(info.st_mode):
            _require(info.st_mode == stat.S_IFDIR | 0o555 and info.st_nlink >= 2)
            if relative == MARKER.parent:
                _require(info.st_ino == PARENT_INODE)
                identity = identity[:6]
            pending.extend(sorted(path.iterdir()))
        elif stat.S_ISLNK(info.st_mode):
            _require(not os.path.isabs(os.readlink(path)) and path.resolve(strict=True).is_relative_to(CACHE))
        else:
            modes = {0o4755} if relative == guard.CHROMIUM_SANDBOX_RELATIVE else {0o444, 0o555}
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                     and stat.S_IMODE(info.st_mode) in modes)
        count += 1
        _require(count <= CACHE_ENTRIES)
        digest.update(json.dumps((str(relative), identity)).encode("ascii"))
    _require(count == CACHE_ENTRIES)
    return digest.hexdigest()


def _validate(guard: ModuleType, *, moved: bool) -> None:
    manifest, raw, _ = guard._read_cache_manifest(CACHE / ".manifest.json")
    _require(hashlib.sha256(raw).hexdigest() == MANIFEST_SHA and manifest["tree_sha256"] == TREE_SHA)
    if moved:
        # Ordinary complete installed validation, with no exclusions or cache writes.
        _require(guard._validate_legacy_fallback_runtime_cache() == manifest)
        protected = guard._protected_release_commits(guard.APP_DIR)
        _require(protected == {CURRENT, PREVIOUS})
        preview = guard.build_runtime_cache_retention_plan(CACHE.parent, protected_commits=protected, keep=1)
        _require(tuple(item.path for item in preview.retained) == (CACHE,))
        return
    ignored = frozenset({Path(".manifest.json")})
    _require(guard._tree_digest(CACHE, ignored_relatives=ignored) == WITH_MARKER_SHA)
    _require(guard._tree_digest(CACHE, ignored_relatives=ignored | {MARKER}) == TREE_SHA)
    _require(manifest["source_commit"] == guard.LEGACY_FALLBACK_RUNTIME_COMMIT
             and manifest["node_archive_sha256"] == guard.LEGACY_FALLBACK_NODE_ARCHIVE_SHA256)
    for path, key, expected in (
        ("web/package-lock.json", "package_lock_sha256", guard.LEGACY_FALLBACK_PACKAGE_LOCK_SHA256),
        ("web/node_modules/playwright-core/browsers.json", "playwright_browsers_sha256",
         guard.LEGACY_FALLBACK_PLAYWRIGHT_BROWSERS_SHA256),
    ):
        _require(manifest[key] == expected == guard._sha256_regular(
            CACHE / path, expected_uid=0, expected_mode=0o444, maximum=4 * 1024 * 1024,
        ))
    guard._assert_playwright_revision(CACHE / "web")
    guard._sandbox_path(CACHE)


def _rename(src: int, name: str, dst: int, target: str) -> None:
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(src, os.fsencode(name), dst, os.fsencode(target), 1) != 0:  # RENAME_NOREPLACE
        raise OSError(ctypes.get_errno(), "rename refused")


def _recover(installer: ModuleType, guard: ModuleType, locks: dict[Path, int], plan: str | None) -> str:
    global _stage
    marker = CACHE / MARKER
    _stage = "idle"
    _idle(installer, guard, locks)
    _stage = "protected"
    refs = _references(installer)
    _stage = "inventory"
    installer._trusted_chain(marker.parent)
    inventory = _inventory(guard, moved=False)
    _stage = "marker"
    with ExitStack() as stack:
        src = _open(stack, marker.parent, os.O_RDONLY | os.O_DIRECTORY)
        dst = _open(stack, PRIVATE, os.O_RDONLY | os.O_DIRECTORY)
        original = installer._regular(marker, mode=0o644, maximum=0)
        _require(original.st_dev == os.fstat(src).st_dev == os.fstat(dst).st_dev == DEVICE)
        _require(original.st_ino == MARKER_INODE and original.st_mtime_ns == original.st_ctime_ns == MARKER_NS)
        file_fd = _open(stack, marker, os.O_RDONLY)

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
        directories = (_identity(os.fstat(src)), _identity(os.fstat(dst)))
        _stage = "provenance"
        _validate(guard, moved=False)
        before = (refs, inventory, _identity(original), directories,
                  tuple(_identity(os.fstat(fd)) for fd in locks.values()))
        digest = hashlib.sha256(json.dumps(before).encode("ascii")).hexdigest()
        _stage = "recheck"
        _require(refs == _references(installer) and inventory == _inventory(guard, moved=False))
        _idle(installer, guard, locks)
        _require(directories == (_identity(os.fstat(src)), _identity(os.fstat(dst))))
        check_location(moved=False, initial=True)
        if plan is None:
            return f"eligible plan_sha256={digest}"
        _stage = "plan"
        _require(plan == digest)
        _stage = "rename"
        _rename(src, marker.name, dst, QUARANTINE)
        try:
            os.fsync(src)
            os.fsync(dst)
            check_location(moved=True)
            _validate(guard, moved=True)
            _require(refs == _references(installer) and inventory == _inventory(guard, moved=True))
            _idle(installer, guard, locks)
            check_location(moved=True)
        except BaseException:
            try:
                _require(refs == _references(installer) and inventory == _inventory(guard, moved=True))
                _idle(installer, guard, locks)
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
    global _stage
    _stage = "entry"
    try:
        _require(os.geteuid() == 0 and sys.flags.isolated and sys.dont_write_bytecode)
        _require(argv == ["check"] or (len(argv) == 2 and argv[0] == "apply"))
        sidecar = Path(__file__)
        digest = hashlib.sha256(_source(sidecar, 0o500)).hexdigest()
        _require(sidecar == PRIVATE / f"platform_live_qa_fallback_marker_recovery-{digest}.py")
        _stage = "installed_sources"
        installer = _load("platform_live_qa_runtime_install")
        installer._require_release_lock()
        name = "platform_live_qa_machine_lock"
        _require(name not in sys.modules)
        sys.modules[name] = _load(name)
        try:
            guard = _load("platform_live_qa_guard")
        finally:
            del sys.modules[name]
        with ExitStack() as stack:
            _stage = "locks"
            locks = _locks(stack, installer, guard)
            status = _recover(installer, guard, locks, argv[1] if len(argv) == 2 else None)
    except BaseException:
        status = f"refused stage={_stage}"
    print(f"FALLBACK_MARKER diagnostics=53003663693/1 status={status}")
    return 0 if status == "quarantined" or status.startswith("eligible ") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
