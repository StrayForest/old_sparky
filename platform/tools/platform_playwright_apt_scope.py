#!/usr/bin/env python3
"""Run fixed CI dependency installs with validated Ubuntu-only APT sources.

The runner's normal Ubuntu source and mirror files are validated and copied
into a private temporary tree. Only its fixed mirror-file URI is rewritten to
the private copy. A late, temporary apt.conf.d entry points apt (including
Playwright's internal sudo apt-get calls) at that source file and an empty
sourceparts directory. Playwright itself still runs as the runner user.
"""

from __future__ import annotations

import os
import pwd
import re
import secrets
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence


class AptScopeError(RuntimeError):
    pass


UBUNTU_SOURCES = Path("/etc/apt/sources.list.d/ubuntu.sources")
UBUNTU_MIRRORS = Path("/etc/apt/apt-mirrors.txt")
OS_RELEASE = Path("/etc/os-release")
APT_CONFIG_DIR = Path("/etc/apt/apt.conf.d")
APT_CONFIG_NAME = "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz.conf"
APT_KEYRING = "/usr/share/keyrings/ubuntu-archive-keyring.gpg"
APT_MIRROR_URI = "mirror+file:/etc/apt/apt-mirrors.txt"
APT_COMPONENTS = {"main", "universe", "restricted", "multiverse"}
APT_SUITES = {
    frozenset({"noble", "noble-updates", "noble-backports"}),
    frozenset({"noble-security"}),
}
APT_URIS = {
    "archive.ubuntu.com",
    "azure.archive.ubuntu.com",
    "security.ubuntu.com",
}


def _parse_deb822(data: bytes) -> list[dict[str, str]]:
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise AptScopeError("ubuntu source file is not UTF-8") from exc
    stanzas: list[dict[str, str]] = []
    stanza: dict[str, str] = {}
    for raw_line in text.splitlines():
        if raw_line.startswith("#"):
            continue
        if not raw_line.strip():
            if stanza:
                stanzas.append(stanza)
                stanza = {}
            continue
        if raw_line[0].isspace() or ":" not in raw_line:
            raise AptScopeError("ubuntu source file has unsupported deb822 syntax")
        key, value = raw_line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if not re.fullmatch(r"[a-z][a-z0-9-]*", key) or not value or key in stanza:
            raise AptScopeError("ubuntu source file has malformed or duplicate fields")
        stanza[key] = value
    if stanza:
        stanzas.append(stanza)
    return stanzas


def validate_ubuntu_sources(data: bytes) -> bytes:
    """Accept only the signed Ubuntu 24.04 archive/security source pair."""
    stanzas = _parse_deb822(data)
    if len(stanzas) != 2:
        raise AptScopeError("expected exactly two Ubuntu source stanzas")
    seen_suites: set[frozenset[str]] = set()
    allowed_fields = {"types", "uris", "suites", "components", "signed-by"}
    for stanza in stanzas:
        if set(stanza) != allowed_fields:
            raise AptScopeError("Ubuntu source fields are not the approved closed set")
        if stanza["types"].split() != ["deb"]:
            raise AptScopeError(
                "Ubuntu source type is not the approved binary package type"
            )
        if stanza["signed-by"] != APT_KEYRING:
            raise AptScopeError("Ubuntu source does not use the pinned archive keyring")
        if set(stanza["components"].split()) != APT_COMPONENTS:
            raise AptScopeError("Ubuntu source components differ from the approved set")
        suites = frozenset(stanza["suites"].split())
        if suites not in APT_SUITES or suites in seen_suites:
            raise AptScopeError("Ubuntu source suites differ from the approved set")
        seen_suites.add(suites)
        uris = stanza["uris"].split()
        if len(uris) != 1:
            raise AptScopeError(
                "Ubuntu source must contain exactly one approved archive URI"
            )
        for uri in uris:
            if uri == APT_MIRROR_URI or re.fullmatch(
                r"mirror\+file:/tmp/oldsparky-playwright-apt-[a-z0-9]{6,32}/apt-mirrors\.txt",
                uri,
            ):
                continue
            match = re.fullmatch(r"https?://([^/:?#]+)(/ubuntu)/?", uri)
            if match is None or not _is_ubuntu_archive_host(match.group(1).lower()):
                raise AptScopeError(
                    "Ubuntu source URI is outside the approved archive hosts"
                )
    if seen_suites != APT_SUITES:
        raise AptScopeError("Ubuntu source suite coverage is incomplete")
    return data


def validate_runner_mirror_list(data: bytes) -> bytes:
    try:
        lines = data.decode("ascii", errors="strict").splitlines()
    except UnicodeDecodeError as exc:
        raise AptScopeError("Ubuntu mirror list is not ASCII") from exc
    parsed: list[tuple[str, int]] = []
    for line in lines:
        match = re.fullmatch(
            r"(https?://[A-Za-z0-9.-]+/ubuntu/)\s+priority:([123])", line
        )
        if match is None:
            raise AptScopeError("Ubuntu mirror list contains an unsupported entry")
        parsed.append((match.group(1), int(match.group(2))))
    approved_tails = [
        ("https://archive.ubuntu.com/ubuntu/", 2),
        ("https://security.ubuntu.com/ubuntu/", 3),
    ]
    has_approved_primary = (
        len(parsed) == 3
        and parsed[0][1] == 1
        and (
            parsed[0][0] == "http://azure.archive.ubuntu.com/ubuntu/"
            or (
                parsed[0][0].startswith("http://")
                and parsed[0][0].endswith("/ubuntu/")
                and _is_aws_ubuntu_region_host(
                    parsed[0][0][len("http://") : -len("/ubuntu/")]
                )
            )
        )
        and parsed[1:] == approved_tails
    )
    if not has_approved_primary and parsed != approved_tails:
        raise AptScopeError(
            "Ubuntu mirror list differs from the runner's signed official mirror set"
        )
    return data


def _is_ubuntu_archive_host(host: str) -> bool:
    return host in APT_URIS or _is_aws_ubuntu_region_host(host)


def _is_aws_ubuntu_region_host(host: str) -> bool:
    suffix = ".ec2.archive.ubuntu.com"
    if not host.endswith(suffix):
        return False
    region = host[: -len(suffix)]
    return (
        len(region) <= 32
        and re.fullmatch(r"(?:[a-z0-9]+-){2,4}[0-9]+", region) is not None
    )


def validate_host_environment(env: dict[str, str]) -> None:
    if (
        env.get("GITHUB_ACTIONS") != "true"
        or env.get("RUNNER_ENVIRONMENT") != "github-hosted"
    ):
        raise AptScopeError("APT source scoping is restricted to GitHub-hosted Actions")
    if env.get("RUNNER_OS") != "Linux":
        raise AptScopeError("APT source scoping requires the Linux runner")
    try:
        fields = dict(
            line.split("=", 1)
            for line in OS_RELEASE.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )
    except OSError as exc:
        raise AptScopeError("runner OS identity is unavailable") from exc
    if (
        fields.get("ID", "").strip('"') != "ubuntu"
        or fields.get("VERSION_ID", "").strip('"') != "24.04"
    ):
        raise AptScopeError("APT source scoping requires Ubuntu 24.04")


def validate_playwright_argv(argv: Sequence[str]) -> None:
    values = list(argv)
    valid = (
        len(values) == 4
        and values[:3]
        == [
            "platform/tools/platform_node.sh",
            "platform/apps/platform_web/node_modules/@playwright/test/cli.js",
            "install-deps",
        ]
        and values[3] in {"webkit", "chromium"}
    )
    direct = values == [
        "./node_modules/.bin/playwright",
        "install",
        "--with-deps",
        "chromium",
        "webkit",
    ]
    if not valid and not direct:
        raise AptScopeError(
            "command is outside the fixed Playwright dependency-install contract"
        )


def validate_dependency_argv(argv: Sequence[str]) -> tuple[str, ...] | None:
    """Return a fixed Ubuntu package set, or validate a Playwright install."""
    values = tuple(argv)
    if values and values[0] == "--install-ubuntu-packages":
        packages = values[1:]
        if packages not in {
            ("nginx-core", "openssl"),
            ("libnss3-tools",),
        }:
            raise AptScopeError("package request is outside the fixed CI allowlist")
        return packages
    validate_playwright_argv(argv)
    return None


def run_apt_package_install(packages: Sequence[str], *, env: dict[str, str]) -> int:
    """Update and install one fixed package set within the same scoped APT state."""

    def exit_code(returncode: int) -> int:
        if returncode == 0:
            return 0
        return returncode if returncode > 0 else 128 - returncode

    update = subprocess.run(["sudo", "apt-get", "update"], check=False, env=env)
    if update.returncode != 0:
        return exit_code(update.returncode)
    install = subprocess.run(
        [
            "sudo",
            "apt-get",
            "install",
            "--yes",
            "--no-install-recommends",
            *packages,
        ],
        check=False,
        env=env,
    )
    return exit_code(install.returncode)


@dataclass(frozen=True)
class AptScope:
    root: Path
    config: Path
    config_bytes: bytes
    root_identity: tuple[int, int]
    config_identity: tuple[int, int]
    source_bytes: bytes
    mirror_bytes: bytes | None = None
    source_identity: tuple[int, int] | None = None
    mirror_file_identity: tuple[int, int] | None = None


SudoRunner = Callable[[Sequence[str], bytes | None], None]


def _sudo(argv: Sequence[str], input_bytes: bytes | None = None) -> None:
    result = subprocess.run(
        ["sudo", "--", *argv],
        input=input_bytes,
        check=False,
        stdout=subprocess.DEVNULL,
    )
    if result.returncode:
        raise AptScopeError("privileged APT scope setup or cleanup failed")


def render_apt_config(root: Path) -> bytes:
    source_path = root / "ubuntu.sources"
    sourceparts = root / "sources.list.d"
    lists = root / "lists"
    return (
        f'Dir::Etc::sourcelist "{source_path}";\n'
        f'Dir::Etc::sourceparts "{sourceparts}";\n'
        f'Dir::State::lists "{lists}";\n'
        'Acquire::Languages "none";\n'
    ).encode("ascii")


def render_scoped_sources(source_bytes: bytes, root: Path) -> bytes:
    marker = APT_MIRROR_URI.encode("ascii")
    if marker not in source_bytes:
        return source_bytes
    if source_bytes.count(marker) != 2:
        raise AptScopeError(
            "runner Ubuntu source mirror references are not the exact two-stanza form"
        )
    replacement = f"mirror+file:{root / 'apt-mirrors.txt'}".encode("ascii")
    scoped = source_bytes.replace(marker, replacement)
    validate_ubuntu_sources(scoped)
    return scoped


def validate_scope_metadata(
    root_info: object,
    source_info: object,
    partial_info: object,
    config_info: object,
    *,
    apt_uid: int,
) -> None:
    if (
        not stat.S_ISDIR(root_info.st_mode)
        or root_info.st_uid != 0
        or stat.S_IMODE(root_info.st_mode) != 0o755
    ):
        raise AptScopeError(
            "APT scope parent is not root-owned and sandbox-traversable"
        )
    if (
        not stat.S_ISREG(source_info.st_mode)
        or source_info.st_uid != 0
        or stat.S_IMODE(source_info.st_mode) != 0o644
    ):
        raise AptScopeError("APT source is not root-owned and sandbox-readable")
    if (
        not stat.S_ISDIR(partial_info.st_mode)
        or partial_info.st_uid != apt_uid
        or stat.S_IMODE(partial_info.st_mode) != 0o700
    ):
        raise AptScopeError("APT lists partial directory has unsafe sandbox ownership")
    if (
        not stat.S_ISREG(config_info.st_mode)
        or config_info.st_uid != 0
        or stat.S_IMODE(config_info.st_mode) != 0o644
    ):
        raise AptScopeError("temporary APT override has unsafe ownership or mode")


def validate_cleanup_identity(
    scope: AptScope,
    root_info: object,
    config_info: object,
    config_bytes: bytes,
) -> None:
    if (
        not stat.S_ISREG(config_info.st_mode)
        or (config_info.st_dev, config_info.st_ino) != scope.config_identity
        or config_info.st_uid != 0
        or stat.S_IMODE(config_info.st_mode) != 0o644
        or config_bytes != scope.config_bytes
    ):
        raise AptScopeError("APT override changed identity; refusing to remove it")
    if (
        not stat.S_ISDIR(root_info.st_mode)
        or (root_info.st_dev, root_info.st_ino) != scope.root_identity
        or root_info.st_uid != 0
        or stat.S_IMODE(root_info.st_mode) != 0o755
    ):
        raise AptScopeError("APT scope tree changed identity; refusing cleanup")


def validate_effective_apt_config(output: str, scope: AptScope) -> None:
    expected = {
        "Dir::Etc::sourcelist": str(scope.root / "ubuntu.sources"),
        "Dir::Etc::sourceparts": str(scope.root / "sources.list.d"),
        "Dir::State::lists": str(scope.root / "lists"),
    }
    observed: dict[str, list[str]] = {key: [] for key in expected}
    for line in output.splitlines():
        for key in expected:
            match = re.fullmatch(rf'{re.escape(key)} "([^"\r\n]*)";', line.strip())
            if match:
                observed[key].append(match.group(1))
    if any(values != [expected[key]] for key, values in observed.items()):
        raise AptScopeError(
            "effective sudo APT source and list paths do not match the temporary scope"
        )


def verify_effective_apt_config(scope: AptScope) -> None:
    result = subprocess.run(
        ["sudo", "--", "env", "-u", "APT_CONFIG", "apt-config", "dump"],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode:
        raise AptScopeError("effective sudo APT configuration could not be verified")
    validate_effective_apt_config(result.stdout, scope)


def remove_partial_override(
    config: Path,
    config_identity: tuple[int, int] | None,
    *,
    sudo_runner: SudoRunner,
    lstat: Callable[[Path], object] = Path.lstat,
) -> None:
    """Remove only the exact root-owned inode created before config writing."""
    if config_identity is None:
        return
    try:
        info = lstat(config)
    except FileNotFoundError:
        return
    if (
        stat.S_ISREG(info.st_mode)
        and (info.st_dev, info.st_ino) == config_identity
        and info.st_uid == 0
    ):
        sudo_runner(["rm", "-f", "--", str(config)], None)


def prepare_scope(
    source_bytes: bytes,
    *,
    mirror_bytes: bytes | None = None,
    apt_config_dir: Path = APT_CONFIG_DIR,
    temp_root: Path = Path("/tmp"),
    sudo_runner: SudoRunner = _sudo,
    token: str | None = None,
) -> AptScope:
    validate_ubuntu_sources(source_bytes)
    uses_mirror_list = APT_MIRROR_URI.encode("ascii") in source_bytes
    if uses_mirror_list:
        if mirror_bytes is None:
            raise AptScopeError(
                "runner Ubuntu mirror list is required for mirror+file sources"
            )
        validate_runner_mirror_list(mirror_bytes)
    token = token or secrets.token_hex(8)
    if not re.fullmatch(r"[a-z0-9]{6,32}", token):
        raise AptScopeError("APT scope token is malformed")
    root = temp_root / f"oldsparky-playwright-apt-{token}"
    config = apt_config_dir / APT_CONFIG_NAME
    if config.exists() or config.is_symlink():
        raise AptScopeError("late APT override path already exists")
    try:
        later = [
            item.name
            for item in apt_config_dir.iterdir()
            if item.name > APT_CONFIG_NAME
        ]
    except FileNotFoundError as exc:
        raise AptScopeError("APT configuration directory is missing") from exc
    if later:
        raise AptScopeError("cannot prove temporary APT override is loaded last")
    if root.exists() or root.is_symlink():
        raise AptScopeError("APT scope temporary root already exists")
    source_path = root / "ubuntu.sources"
    mirror_path = root / "apt-mirrors.txt"
    sourceparts = root / "sources.list.d"
    lists = root / "lists"
    partial = lists / "partial"
    config_bytes = render_apt_config(root)
    scoped_source_bytes = render_scoped_sources(source_bytes, root)
    root_identity: tuple[int, int] | None = None
    config_identity: tuple[int, int] | None = None
    source_identity: tuple[int, int] | None = None
    mirror_file_identity: tuple[int, int] | None = None
    try:
        # mkdir is exclusive: never chmod/chown a colliding path in /tmp.
        sudo_runner(["mkdir", "-m", "0755", "--", str(root)], None)
        root_info = root.lstat()
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or root_info.st_uid != 0
            or stat.S_IMODE(root_info.st_mode) != 0o755
        ):
            raise AptScopeError(
                "APT scope parent is not root-owned and sandbox-traversable"
            )
        root_identity = (root_info.st_dev, root_info.st_ino)
        sudo_runner(
            [
                "install",
                "-d",
                "-o",
                "root",
                "-g",
                "root",
                "-m",
                "0755",
                str(sourceparts),
                str(lists),
            ],
            None,
        )
        sudo_runner(
            ["install", "-d", "-o", "_apt", "-g", "root", "-m", "0700", str(partial)],
            None,
        )
        sudo_runner(["tee", str(source_path)], scoped_source_bytes)
        sudo_runner(["chmod", "0644", str(source_path)], None)
        source_info = source_path.lstat()
        if not stat.S_ISREG(source_info.st_mode) or source_info.st_uid != 0:
            raise AptScopeError(
                "temporary Ubuntu source is not a root-owned regular file"
            )
        source_identity = (source_info.st_dev, source_info.st_ino)
        if mirror_bytes is not None:
            sudo_runner(["tee", str(mirror_path)], mirror_bytes)
            sudo_runner(["chmod", "0644", str(mirror_path)], None)
            mirror_info = mirror_path.lstat()
            if (
                not stat.S_ISREG(mirror_info.st_mode)
                or mirror_info.st_uid != 0
                or stat.S_IMODE(mirror_info.st_mode) != 0o644
            ):
                raise AptScopeError(
                    "temporary Ubuntu mirror list is not a root-owned regular file"
                )
            mirror_file_identity = (mirror_info.st_dev, mirror_info.st_ino)
        sudo_runner(
            [
                "/bin/bash",
                "-c",
                'set -euo pipefail; umask 022; set -C; : > "$1"',
                "oldsparky-apt-scope-create",
                str(config),
            ],
            None,
        )
        config_info = config.lstat()
        if (
            not stat.S_ISREG(config_info.st_mode)
            or config_info.st_uid != 0
            or stat.S_IMODE(config_info.st_mode) != 0o644
        ):
            raise AptScopeError(
                "temporary APT override is not a root-owned regular file"
            )
        config_identity = (config_info.st_dev, config_info.st_ino)
        sudo_runner(["tee", str(config)], config_bytes)
        sudo_runner(["chmod", "0644", str(config)], None)
        verify_effective_apt_config(
            AptScope(
                root=root,
                config=config,
                config_bytes=config_bytes,
                root_identity=root_identity,
                config_identity=config_identity,
                source_bytes=scoped_source_bytes,
                mirror_bytes=mirror_bytes,
                source_identity=source_identity,
                mirror_file_identity=mirror_file_identity,
            )
        )
        root_info = root.lstat()
        config_info = config.lstat()
        source_info = source_path.lstat()
        partial_info = partial.lstat()
        if source_path.read_bytes() != scoped_source_bytes:
            raise AptScopeError("temporary Ubuntu source bytes changed during setup")
        if mirror_bytes is not None and mirror_path.read_bytes() != mirror_bytes:
            raise AptScopeError(
                "temporary Ubuntu mirror list bytes changed during setup"
            )
        validate_scope_metadata(
            root_info,
            source_info,
            partial_info,
            config_info,
            apt_uid=pwd.getpwnam("_apt").pw_uid,
        )
        return AptScope(
            root=root,
            config=config,
            config_bytes=config_bytes,
            root_identity=(root_info.st_dev, root_info.st_ino),
            config_identity=(config_info.st_dev, config_info.st_ino),
            source_bytes=scoped_source_bytes,
            mirror_bytes=mirror_bytes,
            source_identity=source_identity,
            mirror_file_identity=mirror_file_identity,
        )
    except BaseException:
        remove_partial_override(
            config,
            config_identity,
            sudo_runner=sudo_runner,
        )
        if root_identity is not None:
            try:
                root_info = root.lstat()
                if (
                    stat.S_ISDIR(root_info.st_mode)
                    and (root_info.st_dev, root_info.st_ino) == root_identity
                    and root_info.st_uid == 0
                ):
                    sudo_runner(["rm", "-rf", "--", str(root)], None)
            except FileNotFoundError:
                pass
        raise


def cleanup_scope(scope: AptScope, *, sudo_runner: SudoRunner = _sudo) -> None:
    config_info = scope.config.lstat()
    root_info = scope.root.lstat()
    validate_cleanup_identity(scope, root_info, config_info, scope.config.read_bytes())
    source_path = scope.root / "ubuntu.sources"
    source_info = source_path.lstat()
    if (
        not stat.S_ISREG(source_info.st_mode)
        or scope.source_identity is None
        or (source_info.st_dev, source_info.st_ino) != scope.source_identity
        or source_info.st_uid != 0
        or stat.S_IMODE(source_info.st_mode) != 0o644
        or source_path.read_bytes() != scope.source_bytes
    ):
        raise AptScopeError(
            "temporary Ubuntu source changed identity during dependency installation"
        )
    if scope.mirror_bytes is not None:
        mirror_path = scope.root / "apt-mirrors.txt"
        mirror_info = mirror_path.lstat()
        if (
            not stat.S_ISREG(mirror_info.st_mode)
            or scope.mirror_file_identity is None
            or (mirror_info.st_dev, mirror_info.st_ino) != scope.mirror_file_identity
            or mirror_info.st_uid != 0
            or stat.S_IMODE(mirror_info.st_mode) != 0o644
            or mirror_path.read_bytes() != scope.mirror_bytes
        ):
            raise AptScopeError(
                "temporary Ubuntu mirror list changed identity or content"
            )
    sudo_runner(["rm", "-f", "--", str(scope.config)], None)
    sudo_runner(["rm", "-rf", "--", str(scope.root)], None)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] != "--" or len(args) < 2:
        print(
            "usage: platform_playwright_apt_scope.py -- <fixed CI dependency command>",
            file=sys.stderr,
        )
        return 2
    command = args[1:]
    try:
        validate_host_environment(dict(os.environ))
        package_set = validate_dependency_argv(command)
        source_info = UBUNTU_SOURCES.lstat()
        if (
            not stat.S_ISREG(source_info.st_mode)
            or source_info.st_uid != 0
            or stat.S_IMODE(source_info.st_mode) & 0o022
        ):
            raise AptScopeError(
                "Ubuntu source file is not a safe root-owned regular file"
            )
        source_bytes = validate_ubuntu_sources(UBUNTU_SOURCES.read_bytes())
        mirror_bytes = None
        if b"mirror+file:/etc/apt/apt-mirrors.txt" in source_bytes:
            mirror_info = UBUNTU_MIRRORS.lstat()
            if (
                not stat.S_ISREG(mirror_info.st_mode)
                or mirror_info.st_uid != 0
                or stat.S_IMODE(mirror_info.st_mode) & 0o022
            ):
                raise AptScopeError(
                    "runner Ubuntu mirror list is not a safe root-owned regular file"
                )
            mirror_bytes = validate_runner_mirror_list(UBUNTU_MIRRORS.read_bytes())
        scope = prepare_scope(source_bytes, mirror_bytes=mirror_bytes)
    except (AptScopeError, OSError, KeyError) as exc:
        print(f"CI APT source scope refused: {exc}", file=sys.stderr)
        return 2
    result_code = 1
    cleanup_error: Exception | None = None
    try:
        command_env = os.environ.copy()
        command_env.pop("APT_CONFIG", None)
        if package_set is None:
            completed = subprocess.run(command, check=False, env=command_env)
            result_code = (
                completed.returncode
                if completed.returncode >= 0
                else 128 - completed.returncode
            )
        else:
            result_code = run_apt_package_install(package_set, env=command_env)
    finally:
        try:
            cleanup_scope(scope)
        except Exception as exc:  # noqa: BLE001 - cleanup must fail the install closed
            cleanup_error = exc
    if cleanup_error is not None:
        print("CI APT temporary scope cleanup failed", file=sys.stderr)
        return 2
    return result_code


if __name__ == "__main__":
    raise SystemExit(main())
