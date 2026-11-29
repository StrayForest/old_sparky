set -euo pipefail
ci_build_root=/root/old_sparky
sudo rm -rf -- "$ci_build_root"
sudo install -d -o root -g root -m 0755 "$ci_build_root"
sudo cp -a "$GITHUB_WORKSPACE/target-source/." "$ci_build_root/"
sudo chown -R root:root "$ci_build_root"
runtime_tool_cache="$(readlink -f -- "$RUNNER_TOOL_CACHE")"
source_python="${PLATFORM_RELEASE_PYTHON:-}"
source_python_real="$(readlink -f -- "$source_python")"
case "$source_python_real" in
  "$runtime_tool_cache"/Python/3.12.*/*/bin/python3.12) ;;
  *) echo "Release builder Python source is invalid." >&2; exit 1 ;;
esac
source_python_contract="$("$source_python_real" -I -c 'import platform,sys; print(f"{sys.version_info[0]}.{sys.version_info[1]} {sys.platform} {platform.machine()}")')"
[[ "$source_python_contract" == "3.12 linux x86_64" ]] || {
  echo "Release builder Python source is unsupported." >&2
  exit 1
}
source_python_prefix="${source_python_real%/bin/python3.12}"
root_python_prefix="$ci_build_root/python-runtime"
sudo install -d -o root -g root -m 0700 "$root_python_prefix"
sudo cp -a "$source_python_prefix/." "$root_python_prefix/"
sudo chown -R root:root "$root_python_prefix"
root_runtime_python="$root_python_prefix/bin/python3.12"
root_runtime_python_real="$(sudo readlink -f -- "$root_runtime_python")"
case "$root_runtime_python_real" in
  "$root_python_prefix"/*) ;;
  *) echo "Release builder Python copy is not contained." >&2; exit 1 ;;
esac
runtime_symlink_targets="$(sudo find "$root_python_prefix" -type l -print0 \
  | sudo xargs -0 -r -n1 readlink -f)"
if [[ -n "$runtime_symlink_targets" ]]; then
  while IFS= read -r symlink_target; do
    case "$symlink_target" in
      "$root_python_prefix"/*) ;;
      *) echo "Release builder Python symlink escapes its private copy." >&2; exit 1 ;;
    esac
  done <<<"$runtime_symlink_targets"
fi
sudo chmod 0700 "$root_python_prefix"
sudo find "$root_python_prefix" ! -type l -perm /022 -exec chmod go-w -- {} +
[[ "$(sudo stat -c '%u:%g:%a:%F' -- "$root_python_prefix")" == "0:0:700:directory" ]]
[[ "$(sudo stat -c '%u:%g:%F' -- "$root_runtime_python_real")" == "0:0:regular file" ]]
[[ -z "$(sudo find "$root_python_prefix" ! -type l -perm /022 -print -quit)" ]]
root_python_ldd="$(sudo env -i HOME=/root PATH=/usr/bin:/bin \
  LD_LIBRARY_PATH="$root_python_prefix/lib" /usr/bin/ldd "$root_runtime_python_real")"
grep -Fq "libpython3.12.so.1.0 => $root_python_prefix/lib/libpython3.12.so.1.0" <<<"$root_python_ldd"
if grep -Fq "not found" <<<"$root_python_ldd"; then
  echo "Release builder Python runtime has an unresolved shared-library dependency." >&2
  exit 1
fi
root_python_contract="$(sudo env -i HOME=/root PATH=/usr/bin:/bin \
  LD_LIBRARY_PATH="$root_python_prefix/lib" "$root_runtime_python" -I \
  -c 'import platform,sys; print(f"{sys.version_info[0]}.{sys.version_info[1]} {sys.platform} {platform.machine()}")')"
[[ "$root_python_contract" == "3.12 linux x86_64" ]]
root_python_layout="$(sudo env -i HOME=/root PATH=/usr/bin:/bin \
  LD_LIBRARY_PATH="$root_python_prefix/lib" "$root_runtime_python" -I \
  -c 'import sys,sysconfig; paths=sysconfig.get_paths(); print("\n".join((sys.prefix,sys.base_prefix,paths["stdlib"],paths["platstdlib"])))')"
while IFS= read -r runtime_path; do
  case "$runtime_path" in
    "$root_python_prefix"|"$root_python_prefix"/*) ;;
    *) echo "Release builder Python layout escapes its private copy." >&2; exit 1 ;;
  esac
done <<<"$root_python_layout"
sudo env -i HOME=/root PATH=/usr/bin:/bin LD_LIBRARY_PATH="$root_python_prefix/lib" \
  "$root_runtime_python" -I -c 'import ctypes,sqlite3,ssl'
sudo env -i \
  HOME=/root \
  LANG=C.UTF-8 \
  LC_ALL=C.UTF-8 \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  LD_LIBRARY_PATH="$root_python_prefix/lib" \
  "$root_runtime_python" -m venv "$ci_build_root/platform/.venv_platform"
sudo install -d -o root -g root -m 0755 "$ci_build_root/platform/dist/releases"
release_slug="$(/usr/bin/python3 - "$RUNNER_TEMP/deploy-input/platform-production-deploy-input.json" "$TARGET_SHA" <<'PY'
import json
from pathlib import Path
import re
import sys

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
target_sha = sys.argv[2]
release_slug = payload.get("release_slug")
if (
    not isinstance(release_slug, str)
    or re.fullmatch(r"gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}", release_slug) is None
    or not release_slug.endswith(f"-{target_sha[:12]}")
):
    raise SystemExit("deployment handoff release slug is not source-bound")
print(release_slug)
PY
)"
sudo env -i \
  HOME=/root \
  LANG=C.UTF-8 \
  LC_ALL=C.UTF-8 \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  LD_LIBRARY_PATH="$root_python_prefix/lib" \
  PLATFORM_RELEASE_PYTHON="$root_runtime_python" \
  PLATFORM_RELEASE_OUTPUT_DIR="$ci_build_root/platform/dist/releases" \
  PLATFORM_WEB_NEXT_COMPRESSION="$PLATFORM_WEB_NEXT_COMPRESSION" \
  "$ci_build_root/platform/tools/platform_build_release.sh" --release-slug "$release_slug"
release_archive="$(sudo find "$ci_build_root/platform/dist/releases" -maxdepth 1 -type f -name "${release_slug}.tar.gz" -print -quit)"
test -n "$release_archive" || { echo "CI release artifact was not produced" >&2; exit 1; }
release_checksum="${release_archive}.sha256"
sudo test -f "$release_checksum"
release_output="$GITHUB_WORKSPACE/ci-release"
rm -rf -- "$release_output"
install -d -m 0755 "$release_output"
sudo install -m 0644 "$release_archive" "$release_output/$(basename "$release_archive")"
sudo install -m 0644 "$release_checksum" "$release_output/$(basename "$release_checksum")"
sudo chown "$(id -u):$(id -g)" "$release_output/$(basename "$release_archive")" "$release_output/$(basename "$release_checksum")"
(cd "$release_output" && sha256sum -c "$(basename "$release_checksum")")
/usr/bin/python3 - "$release_output/$(basename "$release_archive")" "$TARGET_SHA" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

archive, target_sha = sys.argv[1:]
archive_path = Path(archive)
checksum = hashlib.sha256(archive_path.read_bytes()).hexdigest()
if len(target_sha) != 40 or any(character not in "0123456789abcdef" for character in target_sha):
    raise SystemExit("exact target SHA is malformed")
Path(archive_path.parent / "RELEASE.provenance.json").write_text(
    json.dumps({
        "schema": 1,
        "artifact_file": archive_path.name,
        "artifact_sha256": checksum,
        "source_git_commit": target_sha,
    }, sort_keys=True) + "\n",
    encoding="utf-8",
)
PY
