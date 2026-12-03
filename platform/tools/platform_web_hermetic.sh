#!/usr/bin/env bash
set -euo pipefail

TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ "${1:-}" == "--ci-mode" ]]; then
  shift
  exec bash "$TOOLS_DIR/platform_web_hermetic_ci.sh" "$@"
fi
WEB_ROOT="$(cd "$TOOLS_DIR/../apps/platform_web" && pwd)"
BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/oldsparky-web-hermetic.XXXXXX")"
RUN_ID="oldsparky-web-hermetic-${BASHPID}-$(date +%s%N)"
export PLATFORM_WEB_HERMETIC_RUN_ID="$RUN_ID"

cleanup() {
  local status=$?
  local cleanup_status=0
  trap - EXIT
  trap '' INT TERM HUP
  if "$TOOLS_DIR/platform_node.sh" \
    "$TOOLS_DIR/platform_web_hermetic_cleanup.cjs" cleanup "$RUN_ID"; then
    :
  else
    cleanup_status=$?
    if [[ "$status" -eq 0 ]]; then status="$cleanup_status"; fi
  fi
  if rm -rf -- "$BUILD_DIR"; then
    :
  else
    cleanup_status=$?
    if [[ "$status" -eq 0 ]]; then status="$cleanup_status"; fi
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

cd "$WEB_ROOT"
# Candidate acceptance reporting is a pure, fixed-ID contract; it does not
# start a browser, candidate service, API or database.
"$TOOLS_DIR/platform_node.sh" \
  "$WEB_ROOT/tests/candidate-release/candidate-qa-reporter-contract.cjs"
# The auth lifecycle portion requires the exact GitHub service-container
# targets and the CI-only settings fixture. Refuse before Next build/browser
# provisioning when those safe, isolated services are unavailable.
if [[ ! -x "$TOOLS_DIR/../.venv_platform/bin/python" ]]; then
  echo "AUTH_E2E_PREFLIGHT status=blocked reason=ci_python_runtime_missing" >&2
  exit 2
fi
if ! "$TOOLS_DIR/../.venv_platform/bin/python" \
  "$TOOLS_DIR/../tests/support/auth_lifecycle_e2e_server.py" --preflight; then
  echo "AUTH_E2E_PREFLIGHT status=blocked reason=isolated_services_unavailable" >&2
  exit 2
fi
# Fail before an expensive build when another task owns one of the fixed local
# ports this contour uses. Cleanup remains scoped to the unique run ID above.
"$TOOLS_DIR/platform_node.sh" \
  "$TOOLS_DIR/platform_web_hermetic_cleanup.cjs" preflight \
  3198 3199 3100 3101
# Exercise the same process-ownership cleanup used by the signal/EXIT trap.
"$TOOLS_DIR/platform_node.sh" \
  "$WEB_ROOT/tests/support/web-hermetic-lifecycle-contract.mjs"
# The public live-QA count reporter is privacy-sensitive contract code.  Run
# its pure Node contract in the existing web-hermetic gate without starting a
# browser, server, API or database.
"$TOOLS_DIR/platform_node.sh" \
  "$WEB_ROOT/tests/support/live-count-reporter-contract.cjs"
"$TOOLS_DIR/platform_node.sh" \
  "$WEB_ROOT/tests/support/objective-screenshot-diagnostic-contract.mjs"
"$TOOLS_DIR/platform_node.sh" \
  "$WEB_ROOT/tests/support/web-hermetic-smoke-summary-contract.cjs"
"$TOOLS_DIR/platform_node.sh" \
  "$WEB_ROOT/tests/support/auth-e2e-contract.mjs"
# Ask the pinned Playwright runner to load and enumerate the exact auth spec
# before the standalone build. This is a discovery preflight only: the normal
# full auth lifecycle invocation below remains required and separate.
mkdir -m 700 "$BUILD_DIR/auth-e2e-output"
PLATFORM_AUTH_E2E_CONTROL_FILE="$BUILD_DIR/auth-e2e-control" \
PLATFORM_AUTH_E2E_OUTPUT_DIR="$BUILD_DIR/auth-e2e-output" \
PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
PLATFORM_AUTH_E2E_DISCOVERY_ONLY=1 \
  "$TOOLS_DIR/platform_web_npm.sh" run test:auth-lifecycle-e2e -- --list
# Both isolated Playwright contours use the same localhost API destination in
# the standalone artifact.  The participant contour owns a fresh server on
# this port after smoke exits; no server or database state is shared.
PLATFORM_API_BASE_URL="http://127.0.0.1:3199/api/v1" \
  "$TOOLS_DIR/platform_web_npm.sh" run build
mkdir -p "$BUILD_DIR"
cp -a .next/standalone "$BUILD_DIR/standalone"
cp -a .next/static "$BUILD_DIR/static"
cp -a public "$BUILD_DIR/public"

# Provision a fresh per-run browser root from the checked-in Playwright
# revision and the pinned archive checksums.  Playwright must never fall back
# to a developer or CI user's global cache after cache cleanup.
PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" \
  "$TOOLS_DIR/platform_web_hermetic_browsers.py" \
  --web-root "$WEB_ROOT" \
  --output "$BUILD_DIR/browsers"

# Source-contract assertions read repository code and have no browser/server
# dependency, so run them once in their dedicated runner.
"$TOOLS_DIR/platform_web_npm.sh" run test:source-contract

# This privacy-closed full-stack auth contour uses the same immutable Next
# build, plus the job's disposable PostgreSQL/Redis services and test-only
# loopback Siteverify/SMTP fixtures. Its control token, output and captured
# mail remain under the exact private build directory and are removed by the
# exit trap; no browser trace/video/report is retained or uploaded.
PLATFORM_AUTH_E2E_CONTROL_FILE="$BUILD_DIR/auth-e2e-control" \
PLATFORM_AUTH_E2E_OUTPUT_DIR="$BUILD_DIR/auth-e2e-output" \
PLATFORM_UPLOAD_DIR="$BUILD_DIR/auth-e2e-uploads" \
PLATFORM_MEDIA_STAGING_DIR="$BUILD_DIR/auth-e2e-media-staging" \
PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" \
PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
  "$TOOLS_DIR/platform_web_npm.sh" run test:auth-lifecycle-e2e

# The smoke and participant contours remain separate Playwright runs with
# separate API server processes and server environments. They consume the
# same immutable standalone build sequentially, which removes the proven
# duplicate Next build without sharing a running server or a database.
PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" \
PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
  "$TOOLS_DIR/platform_web_npm.sh" run test:smoke

PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" \
PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
  "$TOOLS_DIR/platform_web_npm.sh" run test:participant-progressive
PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" \
PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
  "$TOOLS_DIR/platform_web_npm.sh" run test:ssr-diagnostic-e2e

# A separate local-only WebKit contour reproduces image lazy-loading timing in
# the browser engine used by public mobile QA. It uses checked-in fixtures,
# fulfills image requests locally and writes Playwright output under BUILD_DIR.
PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" \
PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \
  "$TOOLS_DIR/platform_web_npm.sh" run test:image-inventory:webkit

# The WebKit fixture writes closed producer payloads into this exact private
# build directory. Feed those generated bytes through the same reporter and
# release guard contracts before the build directory is cleaned up.
PLATFORM_WEB_IMAGE_INVENTORY_BODY_FIXTURE="$BUILD_DIR/producer-image-inventory-body-v2.json" \
PLATFORM_WEB_IMAGE_INVENTORY_BODY_REQUEST_FIXTURE="$BUILD_DIR/producer-browser-request-failures-body-v1.json" \
PLATFORM_WEB_IMAGE_INVENTORY_HOOK_FIXTURE="$BUILD_DIR/producer-image-inventory-hook-v2.json" \
PLATFORM_WEB_IMAGE_INVENTORY_REQUEST_FAILURE_FIXTURE="$BUILD_DIR/producer-browser-request-failures-hook-v1.json" \
PLATFORM_WEB_IMAGE_INVENTORY_BOTH_FIXTURE="$BUILD_DIR/producer-image-inventory-both-v2.json" \
PLATFORM_WEB_IMAGE_INVENTORY_BOTH_REQUEST_FIXTURE="$BUILD_DIR/producer-browser-request-failures-both-v1.json" \
  "$TOOLS_DIR/platform_node.sh" tests/support/live-count-reporter-contract.cjs
