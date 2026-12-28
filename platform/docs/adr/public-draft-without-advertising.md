# Public Draft without advertising

- Status: Accepted
- Date: 2026-12-28
- Owner: Platform maintainers
- Supersedes in part: The placement decision in [Public Draft edge boundary](public-draft-edge-boundary.md).

## Context

The [public site](../product-reference.md#public-surface) excludes advertising from its scope.
Draft runs on a separate Cloudflare Worker with its own assets and response headers.

## Decision

Remove the placement, publisher script and associated network permissions from Draft.
Allow scripts and stylesheets from the same origin, inline style attributes for
the draft controls, and images from the same origin and the public asset CDN.
Limit connections to the same origin and its WebSocket endpoint. Block frames.

## Consequences

The [Draft release checks](../../apps/platform_draft/README.md) verify the
independently published Worker and static assets. Online rooms, captain authority
and Solo mode keep their existing behavior.
