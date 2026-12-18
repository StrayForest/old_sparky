set -euo pipefail
case "${REUSE_REQUIRED:-false}" in
  true|false) ;;
  *) echo "Validated release reuse route is malformed." >&2; exit 1 ;;
esac
case "${WORKFLOW_MODE:-}" in
  deploy|baseline-reconcile|recovery-deploy) ;;
  *) echo "Production release builder mode is malformed." >&2; exit 1 ;;
esac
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
reuse_builder_args=()
if [[ "$REUSE_REQUIRED" == true ]]; then
  if [[ ( "$WORKFLOW_MODE" != deploy && "$WORKFLOW_MODE" != baseline-reconcile ) \
    || "$WEB_COMPRESSION" != enabled || "$PLATFORM_WEB_NEXT_COMPRESSION" != true \
    || "$GITHUB_REPOSITORY" != StrayForest/old_sparky \
    || "$GITHUB_REF" != refs/heads/dev || "$GITHUB_SHA" != "$TARGET_SHA" \
    || ! "$CLASSIFIER_RUN_ID" =~ ^[1-9][0-9]{0,31}$ \
    || ! "$CLASSIFIER_RUN_ATTEMPT" =~ ^[1-9][0-9]{0,31}$ || -z "${GH_TOKEN:-}" ]]; then
    echo "Canonical release reuse is incompatible with this dispatch." >&2
    exit 1
  fi
  reuse_source_dir="$RUNNER_TEMP/platform-release-reuse-${CLASSIFIER_RUN_ID}-${CLASSIFIER_RUN_ATTEMPT}"
  [[ ! -e "$reuse_source_dir" && ! -L "$reuse_source_dir" ]]
  /usr/bin/python3 -I \
    "$GITHUB_WORKSPACE/target-source/platform/tools/platform_security_release_reuse.py" fetch \
    --repository "$GITHUB_REPOSITORY" \
    --repository-root "$GITHUB_WORKSPACE/target-source" \
    --run-id "$CLASSIFIER_RUN_ID" \
    --run-attempt "$CLASSIFIER_RUN_ATTEMPT" --source-sha "$TARGET_SHA" \
    --output-dir "$reuse_source_dir" --github-output "$GITHUB_OUTPUT"
  [[ "$(stat -c '%u:%a:%h:%F' -- "$reuse_source_dir")" == "$(id -u):700:2:directory" ]]
  reuse_archives=("$reuse_source_dir"/gha-runtime-"$CLASSIFIER_RUN_ID"-"$CLASSIFIER_RUN_ATTEMPT"-*.tar.gz)
  (( ${#reuse_archives[@]} == 1 ))
  reuse_source_archive="${reuse_archives[0]}"
  reuse_source_slug="$(basename -- "$reuse_source_archive" .tar.gz)"
  [[ "$reuse_source_slug" =~ ^gha-runtime-${CLASSIFIER_RUN_ID}-${CLASSIFIER_RUN_ATTEMPT}-[0-9]{8}T[0-9]{6}Z$ ]]
  reuse_source_checksum="$reuse_source_archive.sha256"
  reuse_source_manifest="$reuse_source_dir/reuse-manifest.json"
  [[ -f "$reuse_source_archive" && ! -L "$reuse_source_archive" ]]
  [[ -f "$reuse_source_checksum" && ! -L "$reuse_source_checksum" ]]
  [[ -f "$reuse_source_manifest" && ! -L "$reuse_source_manifest" ]]
  reuse_integrity="$(/usr/bin/python3 -I - \
    "$reuse_source_dir/source-artifact-identity.json" \
    "$TARGET_SHA" "$CLASSIFIER_RUN_ID" "$CLASSIFIER_RUN_ATTEMPT" "$reuse_source_slug" <<'PY'
import json
import os
from pathlib import Path
import re
import stat
import sys

identity_path = Path(sys.argv[1])
expected_sha, expected_run, expected_attempt, expected_slug = sys.argv[2:]
metadata = identity_path.lstat()
if (
    not stat.S_ISREG(metadata.st_mode)
    or stat.S_ISLNK(metadata.st_mode)
    or metadata.st_uid != os.geteuid()
    or metadata.st_nlink != 1
    or stat.S_IMODE(metadata.st_mode) != 0o600
    or identity_path.resolve(strict=True) != identity_path
):
    raise SystemExit("source artifact identity metadata is invalid")
payload = json.loads(identity_path.read_text(encoding="ascii"))
expected_keys = {
    "schema", "artifact_id", "artifact_digest", "artifact_size", "source_sha",
    "security_run_id", "security_run_attempt", "source_release_slug",
    "source_archive_sha256", "source_checksum_sha256", "source_reuse_manifest_sha256",
}
if (
    set(payload) != expected_keys
    or type(payload.get("schema")) is not int
    or payload["schema"] != 1
    or payload.get("source_sha") != expected_sha
    or payload.get("security_run_id") != expected_run
    or payload.get("security_run_attempt") != expected_attempt
    or payload.get("source_release_slug") != expected_slug
    or not isinstance(payload.get("artifact_id"), str)
    or re.fullmatch(r"[1-9][0-9]{0,31}", payload["artifact_id"]) is None
    or not isinstance(payload.get("artifact_digest"), str)
    or re.fullmatch(r"sha256:[0-9a-f]{64}", payload["artifact_digest"]) is None
    or not isinstance(payload.get("artifact_size"), str)
    or re.fullmatch(r"[1-9][0-9]{0,31}", payload["artifact_size"]) is None
):
    raise SystemExit("source artifact identity binding is invalid")
hashes = [
    payload.get("source_archive_sha256"),
    payload.get("source_checksum_sha256"),
    payload.get("source_reuse_manifest_sha256"),
]
if any(not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None for value in hashes):
    raise SystemExit("source artifact transfer digest is invalid")
print("\n".join(hashes))
PY
  )"
  mapfile -t reuse_integrity_hashes <<<"$reuse_integrity"
  (( ${#reuse_integrity_hashes[@]} == 3 ))
  reuse_input="$ci_build_root/platform/dist/reuse-input"
  sudo install -d -o root -g root -m 0700 "$reuse_input"
  sudo install -o root -g root -m 0600 -- "$reuse_source_archive" "$reuse_input/$reuse_source_slug.tar.gz"
  sudo install -o root -g root -m 0600 -- "$reuse_source_checksum" "$reuse_input/$reuse_source_slug.tar.gz.sha256"
  sudo install -o root -g root -m 0600 -- "$reuse_source_manifest" "$reuse_input/reuse-manifest.json"
  reuse_root_files=(
    "$reuse_input/$reuse_source_slug.tar.gz"
    "$reuse_input/$reuse_source_slug.tar.gz.sha256"
    "$reuse_input/reuse-manifest.json"
  )
  for index in "${!reuse_root_files[@]}"; do
    root_file="${reuse_root_files[$index]}"
    [[ "$(sudo stat -c '%u:%g:%a:%h:%F' -- "$root_file")" == "0:0:600:1:regular file" ]]
    installed_sha="$(sudo sha256sum -- "$root_file" | awk '{print $1}')"
    [[ "$installed_sha" == "${reuse_integrity_hashes[$index]}" ]] || {
      echo "Canonical release reuse transfer digest mismatch." >&2
      exit 1
    }
  done
  reuse_builder_args+=(
    --reuse-artifact "$reuse_input/$reuse_source_slug.tar.gz"
    --reuse-checksum "$reuse_input/$reuse_source_slug.tar.gz.sha256"
    --reuse-manifest "$reuse_input/reuse-manifest.json"
    --reuse-release-slug "$reuse_source_slug"
    --reuse-security-run-id "$CLASSIFIER_RUN_ID"
    --reuse-security-run-attempt "$CLASSIFIER_RUN_ATTEMPT"
  )
fi
sudo env -i \
  HOME=/root \
  LANG=C.UTF-8 \
  LC_ALL=C.UTF-8 \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  LD_LIBRARY_PATH="$root_python_prefix/lib" \
  PLATFORM_RELEASE_PYTHON="$root_runtime_python" \
  PLATFORM_RELEASE_OUTPUT_DIR="$ci_build_root/platform/dist/releases" \
  PLATFORM_WEB_NEXT_COMPRESSION="$PLATFORM_WEB_NEXT_COMPRESSION" \
  "$ci_build_root/platform/tools/platform_build_release.sh" --release-slug "$release_slug" "${reuse_builder_args[@]}"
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
