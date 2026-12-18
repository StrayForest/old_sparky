# Host-tools source-bound artifact verification

Use this procedure with route (a) in the
[host-tools provisioning ADR](production-host-tools-provisioning.md#one-time-operator-provisioning-out-of-band).
It binds the preflight run and GitHub artifact to exact source and content. It
does not authorize publication by itself. Normal production host-tools
provenance uses GitHub API source/run/attempt/artifact evidence plus an
independent **P**-pinned **C** content and mode comparison; it does not require
a Sigstore lookup.

## Prepare the pinned GitHub CLI

Before route (a), dispatch its read-only `mode=preflight` run. The operator
helper requires an isolated, qualified GitHub CLI v2.105.0 for authenticated
API reads and artifact download. Use the official binary below; do not use
`gh` from `PATH`, skip source/artifact verification, or change system packages.

The GitHub CLI Linux amd64 archive must match the asset digest in the official
v2.105.0 release API response. The response is retrieved over HTTPS but is not
a detached signature. Stop if the asset name/digest or downloaded archive hash
does not match the pinned value.

```sh
set -euo pipefail
umask 077
GH_TMP="$(mktemp -d /tmp/platform-gh-attestation.XXXXXX)"
trap 'rm -rf -- "$GH_TMP"' EXIT
API_JSON="$GH_TMP/release.json"
/usr/bin/curl --fail --location --silent --show-error \
  --output "$API_JSON" \
  https://api.github.com/repos/cli/cli/releases/tags/v2.105.0
/usr/bin/python3.12 -I -B - "$API_JSON" <<'PY'
import json
import sys
release = json.load(open(sys.argv[1], encoding="utf-8"))
matches = [asset.get("digest") for asset in release["assets"]
           if asset.get("name") == "gh_2.105.0_linux_amd64.tar.gz"]
if matches != ["sha256:79e7ab5db738c48777b696e374f8b428f0647debfb424f44d2f426370407fe2f"]:
    raise SystemExit("official GitHub CLI release asset digest mismatch")
PY
ARCHIVE="$GH_TMP/gh_2.105.0_linux_amd64.tar.gz"
/usr/bin/curl --fail --location --silent --show-error \
  --output "$ARCHIVE" \
  https://github.com/cli/cli/releases/download/v2.105.0/gh_2.105.0_linux_amd64.tar.gz
printf '%s  %s\n' \
  79e7ab5db738c48777b696e374f8b428f0647debfb424f44d2f426370407fe2f \
  "$ARCHIVE" | /usr/bin/sha256sum --check -
/usr/bin/tar -xzf "$ARCHIVE" -C "$GH_TMP" \
  --no-same-owner --no-same-permissions --strip-components=1 \
  gh_2.105.0_linux_amd64/bin/gh
GH="$GH_TMP/bin/gh"
test -x "$GH"
"$GH" version | /usr/bin/grep -q '^gh version 2.105.0 '
"$GH" api --help >/dev/null
```

Keep the mode-0700 temporary directory, `GH`, and cleanup trap in scope for the
operator command. The trap removes only this exact temporary directory on
exit. The official release API asset digest is transport metadata, not a
detached signature; the CLI executable is trusted here only after its archive
hash and exact version/path check pass.

## Verify the exact preflight and bundle

Keep the identities separate: `TARGET_SHA` (**P**) is the reviewed `dev`
commit that pins **C**; `HOST_TOOLS_SHA` (**C**) names the bundle source; the
GitHub artifact API digest authenticates the uploaded outer ZIP, not the inner
host-tools bundle. Do not use a pull-request candidate artifact or a bundle
from an AUTO parent or deployment child. This operator supports route (a)
only; production AUTO/deploy consumers apply their own exact-run checks as
defined in the [host-tools provisioning ADR](production-host-tools-provisioning.md).

The operator fetches the exact Security **P** and preflight **P** run/attempt
through the authenticated GitHub API. The Security run must be successful and
match the repository, workflow path, event, `dev` branch and **P**. The
preflight must be the exact `Platform production deploy` `workflow_dispatch`
at **P**, with the dispatch-input artifact proving `mode=preflight` and the
Security run/attempt. Its closed job graph must have the successful dispatch
validator and bundle builder, the sole expected failure in immutable host
capability verification, and the exact preflight-mode skipped job set. The
failed step log is fetched by exact job ID and positive step number; it must
contain the pinned-**C**-missing diagnostic and terminal exit 10. Any extra,
missing, duplicate, renamed or differently concluded job or step makes the
artifact ineligible.

The `Verify and seal exact target and baseline archives` job belongs to that
closed graph and must be skipped in `preflight` mode. Its workflow conditions
limit it to successful target `deploy`, exact no-op/runtime-required
`recovery-deploy`, and app-bearing `baseline-reconcile` inputs; do not broaden
the operator's preflight skip set to accept other unexpected jobs.

The helper requires the exact input-artifact and bundle-artifact IDs. It
re-fetches each GitHub API artifact record and binds its ID, expected name,
preflight run ID/head **P**, attempt when supplied, expiration state, size and
SHA-256 digest. The bundle name is
`platform-host-tools-bundle-<preflight-run-id>-<attempt>`; the input name is
`platform-production-deploy-input-<preflight-run-id>-<attempt>`. It downloads
by artifact ID and checks exact size and outer API digest before parsing. The
outer ZIP has a closed inventory: `platform-host-tools-bundle.zip` plus the
fixed contract files for source SHA, toolset version, manifest digest,
capabilities digest, member hashes and member modes. Duplicates, extra or
missing paths, unsafe types/modes, oversized members, excess aggregate size or
digest mismatch fail closed.

The helper independently resolves **C** from the clean **P** checkout using
the pinned source resolver and validates the inner bundle with the verifier
from **P**. The fixed v5 inventory contains 45 members. Every member's bytes,
size and mode are checked against **C**'s exact source tree; contract files are
recomputed against those members and the manifest. The manifest is untrusted
input and cannot establish its own hashes. The helper does not execute or
install any artifact member before these checks pass. A recomputed manifest or
ZIP therefore cannot authorize bytes that differ from the source selected by
**P**.

Before publication, the operator revalidates current **P**, the **P**→**C** pin,
both artifact API records and outer digest, successful builder/sole eligible
missing-**C** failure, and the source/mode comparison. It also rechecks the
active release, lock-helper identity, absence of competing operations and the
canonical release then LiveQA locks. It publishes only by no-replace rename,
then invokes the fixed installed `host-capabilities` self-test. The root-only
receipt binds the Security and preflight run/attempt, builder and failed job
IDs, bundle artifact ID/name/API digest, outer and inner SHA-256, source SHA,
manifest and member contract digests, missing-generation log digest, self-test
and published inode. Temporary downloads and logs are removed. A failed
check aborts provisioning and cannot be retried with weaker evidence. A fresh
same-**P** `mode=preflight` must pass fully after installation; this procedure
does not dispatch or authorize application activation.
