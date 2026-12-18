#!/usr/bin/env bash
set -euo pipefail

TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WEB_ROOT="$(cd "$TOOLS_DIR/../apps/platform_web" && pwd)"
PLATFORM_ROOT="$(cd "$TOOLS_DIR/.." && pwd)"
MODE="${1:-}"
shift || true
BUILD_DIR="${PLATFORM_WEB_HERMETIC_BUILD_DIR:-${RUNNER_TEMP:-/tmp}/platform-web-build-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}-${MODE}}"
TIMING_REPORT="${PLATFORM_WEB_HERMETIC_TIMING_REPORT:-}"
ARTIFACT_DIR="${PLATFORM_WEB_HERMETIC_ARTIFACT_DIR:-}"
RUN_ID="oldsparky-web-hermetic-ci-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}-${BASHPID}"
PYTHON_BIN="${PLATFORM_PYTHON:-python3}"
export PLATFORM_WEB_HERMETIC_RUN_ID="$RUN_ID"

timed() {
  local phase="$1"
  shift
  if [[ -n "$TIMING_REPORT" ]]; then
    "$PYTHON_BIN" "$TOOLS_DIR/platform_web_hermetic_timing.py" run \
      --report "$TIMING_REPORT" --phase "$phase" -- "$@"
  else
    "$@"
  fi
}

cleanup() {
  local status=$?
  trap - EXIT
  "$TOOLS_DIR/platform_node.sh" "$TOOLS_DIR/platform_web_hermetic_cleanup.cjs" cleanup "$RUN_ID" || true
  if [[ -n "${RUNNER_TEMP:-}" && "$BUILD_DIR" == "$RUNNER_TEMP"/platform-web-build-* ]]; then
    rm -rf -- "$BUILD_DIR"
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cd "$WEB_ROOT"

if [[ "$MODE" == "build" || "$MODE" == "core" ]]; then
  "$TOOLS_DIR/platform_node.sh" "$WEB_ROOT/tests/candidate-release/candidate-qa-reporter-contract.cjs"
fi

case "$MODE" in
  build)
    [[ -n "$ARTIFACT_DIR" ]] || { echo "Web artifact output is required" >&2; exit 2; }
    mkdir -m 700 -p "$BUILD_DIR"
    PLATFORM_API_BASE_URL="http://127.0.0.1:3199/api/v1" \
      timed build "$TOOLS_DIR/platform_web_npm.sh" run build
    mkdir -p "$ARTIFACT_DIR/tree"
    cp -a .next/standalone "$ARTIFACT_DIR/tree/standalone"
    cp -a .next/static "$ARTIFACT_DIR/tree/static"
    cp -a public "$ARTIFACT_DIR/tree/public"
    "$PYTHON_BIN" "$TOOLS_DIR/platform_web_hermetic_artifact.py" create \
      --source-root "$ARTIFACT_DIR/tree" \
      --bundle "$ARTIFACT_DIR/web-build.tar.gz" \
      --manifest "$ARTIFACT_DIR/web-build.json" \
      --source-sha "$GITHUB_SHA" --run-id "$GITHUB_RUN_ID" --run-attempt "$GITHUB_RUN_ATTEMPT"
    rm -rf -- "$ARTIFACT_DIR/tree"
    ;;
  core|smoke)
    [[ -n "${PLATFORM_WEB_HERMETIC_ARTIFACT_DIR:-}" ]] || { echo "Web artifact input is required" >&2; exit 2; }
    mkdir -m 700 -p "$(dirname "$BUILD_DIR")"
    "$PYTHON_BIN" "$TOOLS_DIR/platform_web_hermetic_artifact.py" verify \
      --bundle "$ARTIFACT_DIR/web-build.tar.gz" --manifest "$ARTIFACT_DIR/web-build.json" \
      --destination "$BUILD_DIR" --source-sha "$GITHUB_SHA" \
      --run-id "$GITHUB_RUN_ID" --run-attempt "$GITHUB_RUN_ATTEMPT"
    ;;
  *) echo "Web CI mode must be build, core or smoke" >&2; exit 2 ;;
esac

if [[ "${1:-}" == "--verify-only" ]]; then
  exit 0
fi

if [[ "$MODE" == "core" ]]; then
  "$TOOLS_DIR/platform_node.sh" "$TOOLS_DIR/platform_web_hermetic_cleanup.cjs" preflight 3198 3199 3100 3101
  "$TOOLS_DIR/platform_node.sh" "$WEB_ROOT/tests/support/web-hermetic-lifecycle-contract.mjs"
  "$TOOLS_DIR/platform_node.sh" "$WEB_ROOT/tests/support/live-count-reporter-contract.cjs"
  "$TOOLS_DIR/platform_node.sh" "$WEB_ROOT/tests/support/objective-screenshot-diagnostic-contract.mjs"
  "$TOOLS_DIR/platform_node.sh" "$WEB_ROOT/tests/support/web-hermetic-smoke-summary-contract.cjs"
  "$TOOLS_DIR/platform_node.sh" "$WEB_ROOT/tests/support/auth-e2e-contract.mjs"
  mkdir -m 700 -p "$BUILD_DIR/auth-e2e-output"
  PLATFORM_AUTH_E2E_CONTROL_FILE="$BUILD_DIR/auth-e2e-control" \
  PLATFORM_AUTH_E2E_OUTPUT_DIR="$BUILD_DIR/auth-e2e-output" \
  PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" PLATFORM_AUTH_E2E_DISCOVERY_ONLY=1 \
    "$TOOLS_DIR/platform_web_npm.sh" run test:auth-lifecycle-e2e -- --list
  PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" "$TOOLS_DIR/platform_web_hermetic_browsers.py" \
    --web-root "$WEB_ROOT" --output "$BUILD_DIR/browsers"
  PLATFORM_WEB_HERMETIC_STATIC_DIR="$BUILD_DIR/static" \
    timed source-contract "$TOOLS_DIR/platform_web_npm.sh" run test:source-contract
  PLATFORM_AUTH_E2E_CONTROL_FILE="$BUILD_DIR/auth-e2e-control" \
  PLATFORM_AUTH_E2E_OUTPUT_DIR="$BUILD_DIR/auth-e2e-output" \
  PLATFORM_UPLOAD_DIR="$BUILD_DIR/auth-e2e-uploads" \
  PLATFORM_MEDIA_STAGING_DIR="$BUILD_DIR/auth-e2e-media-staging" \
  PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
    timed auth "$TOOLS_DIR/platform_web_npm.sh" run test:auth-lifecycle-e2e
  PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
    timed progressive "$TOOLS_DIR/platform_web_npm.sh" run test:participant-progressive
  PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
    timed ssr "$TOOLS_DIR/platform_web_npm.sh" run test:ssr-diagnostic-e2e
  PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
    timed webkit "$TOOLS_DIR/platform_web_npm.sh" run test:image-inventory:webkit
  PLATFORM_WEB_IMAGE_INVENTORY_BODY_FIXTURE="$BUILD_DIR/producer-image-inventory-body-v2.json" \
  PLATFORM_WEB_IMAGE_INVENTORY_BODY_REQUEST_FIXTURE="$BUILD_DIR/producer-browser-request-failures-body-v1.json" \
  PLATFORM_WEB_IMAGE_INVENTORY_HOOK_FIXTURE="$BUILD_DIR/producer-image-inventory-hook-v2.json" \
  PLATFORM_WEB_IMAGE_INVENTORY_REQUEST_FAILURE_FIXTURE="$BUILD_DIR/producer-browser-request-failures-hook-v1.json" \
  PLATFORM_WEB_IMAGE_INVENTORY_BOTH_FIXTURE="$BUILD_DIR/producer-image-inventory-both-v2.json" \
  PLATFORM_WEB_IMAGE_INVENTORY_BOTH_REQUEST_FIXTURE="$BUILD_DIR/producer-browser-request-failures-both-v1.json" \
    "$TOOLS_DIR/platform_node.sh" tests/support/live-count-reporter-contract.cjs
elif [[ "$MODE" == "smoke" ]]; then
  (( $# == 0 )) || { echo "smoke projects must come from the fixed runner environment" >&2; exit 2; }
  IFS=, read -r -a projects <<< "${PLATFORM_WEB_HERMETIC_EXPECTED_PROJECTS:-}"
  (( ${#projects[@]} == 2 )) || { echo "smoke mode requires exactly two projects" >&2; exit 2; }
  [[ "${projects[0]}" != "${projects[1]}" ]] || { echo "smoke projects must be distinct" >&2; exit 2; }
  case "${projects[0]},${projects[1]}" in
    desktop,mobile-layout|wide-1300,tablet-820) ;;
    *) echo "smoke project pair is not in the fixed matrix" >&2; exit 2 ;;
  esac
  for project in "${projects[@]}"; do
    case "$project" in desktop|wide-1300|tablet-820|mobile-layout) ;; *) echo "unknown smoke project" >&2; exit 2 ;; esac
  done
  PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" "$TOOLS_DIR/platform_web_hermetic_browsers.py" \
    --web-root "$WEB_ROOT" --output "$BUILD_DIR/browsers" --profile smoke
  args=()
  for project in "${projects[@]}"; do args+=("--project=$project"); done
  PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
    timed smoke "$TOOLS_DIR/platform_web_npm.sh" run test:smoke -- "${args[@]}"
fi
