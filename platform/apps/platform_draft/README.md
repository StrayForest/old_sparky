# Old Sparky Draft

Standalone public Deadlock picks/bans tool for `https://old-sparky.com/draft`.

## Boundary

- `/draft*` is served by Cloudflare, not the Old Sparky VPS.
- Static UI has no Next.js/FastAPI/auth dependency.
- The browser policy permits same-origin scripts and API requests, the
  same-host room WebSocket and the immutable hero CDN. Inline style
  attributes supply dynamic layout values.
- Solo mode is browser-only.
- [Draft controls and invitations](../../docs/product-reference.md#standalone-draft)
  cover the setup, lobby, active turn and completed lineup.
- Online mode uses Cloudflare Durable Objects plus WebSocket Hibernation.
- Online rooms start in a waiting lobby. Each captain claims a seat, may rename
  that team, and must press Ready; drafting starts only after both connected
  captains are ready.
- Lobby edits use the room version. Presence-only updates do not confirm a
  rename. A queued Ready waits for the captain's requested name to appear
  in the room. After six conflicting writes the client shows the server's
  name and asks the captain to confirm again.
- Standard room creation exposes team format, bans per team (0–3), first mover,
  finite timer (30/45/60/90 seconds) and an editable pick/ban sequence. The
  selected format and ban count are per-team quotas shown beside the two
  sequence rows. Manual edits cannot exceed those quotas, and the Worker
  validates the submitted sequence again before creating the room.
- A turn deadline always advances the authoritative sequence with the first
  unused hero as an automatic pick or ban. Only connected captains send
  deadline notifications. Spectators wait for the Worker update. There is
  no pause state.
- A completed draft stays on its current room or Solo screen. Draft does not
  create a separate result route or shareable result link.
- No PostgreSQL, Redis, Celery or durable draft history.
- Active room storage exists only so hibernated WebSockets can resume; it is deleted when a room completes or expires.

## Hero media

The header logo and team illustrations are same-origin static assets.
Keep `public/old-sparky.webp`, `public/frost.webp`, `public/rain.webp` and
the `-portrait`, `-square` and `-wide` versions of both illustrations in
`build-assets.mjs`. Verify that all nine WebPs appear in `dist/draft/`.
They are separate from the hero roster and R2 prefix.

The browser reads immutable optimized hero thumbnails from:

`https://cdn.old-sparky.com/draft/heroes/<asset-set-sha256>/<hero>.webp`

The production workflow hashes the sorted generated WebP filenames and byte
digests, writes that asset-set digest into the compiled roster, uploads the
candidate's thumbnails to its matching R2 prefix, and verifies every CDN
response byte before activating the Worker. Keep prior prefixes so open rooms
and cached clients can continue reading their pinned hero images. The static
asset builder defaults to `v1` locally. Production builds pass it the digest
from the thumbnail generator.

Keep the 44 entries in `public/heroes.js` in sync with the
[web hero PNGs](../platform_web/public/assets/heroes/README.md). Preserve each public
`draft_id` for room actions. If the generated filename differs from that ID,
provide its WebP stem as the third field. For example, Violet uses room ID
`artist` and thumbnail `violet.webp`.

The Worker refreshes the selectable roster from the public
`/api/v1/content/game-assets` endpoint and caches it for five minutes. It only
accepts the configured HTTPS origin and path, requests with manual redirect
handling, and rejects redirects before reading a response body. For known
IDs the Worker puts the generated thumbnail first, then validated image
alternatives from the catalog. If the source is unavailable, the Worker
keeps its last cached roster or uses the bundled roster. New rooms pin the
roster they received. Existing rooms keep their original roster.

## Cloudflare deploy

The repository workflow expects GitHub Actions secrets:

- `CLOUDFLARE_API_TOKEN`
- `CLOUDFLARE_ACCOUNT_ID`

The token needs the minimum permissions required to deploy the Worker/Durable Object and manage the route for `old-sparky.com`.
Mutable Draft UI assets are sent with `no-store` cache headers so a previous CDN copy cannot keep an old interface live. The Worker labels the cache status returned by its internal Static Assets fetch as `X-Old-Sparky-Draft-Asset-Cache-Status` instead of exposing it as the outer response's `CF-Cache-Status`; the release smoke-check compares each live mutable asset byte-for-byte with the just-built artifact. Hero objects remain immutable under their versioned R2 namespace.

Before any Cloudflare write, the release workflow runs the packaged candidate
through the pinned Wrangler local runtime with local Durable Objects and Static
Assets. With catalog refresh disabled, `/draft/api/heroes` must match all 44
entries in `public/heroes.js` in order, including Baba. Each ID and name must
have its own exact portrait URL under the verified manifest digest. Each WebP
must appear once. If acceptance fails, check the roster against the generated
filenames and fix the mapping before publishing. The workflow also creates a
disposable local room and checks the room-creation status, room code and
bounded captain-token fields. After activation it uses read-only GET checks.

Local development uses Wrangler, for example:

```bash
cd platform/apps/platform_draft
../../tools/platform_web_npm.sh ci
../../tools/platform_web_npm.sh exec -- wrangler dev --local
```

Production publication runs through the repository workflow; do not deploy the
Worker or write R2 assets from an operator workstation.

### Failed post-activation smoke

A failed read-only smoke happens after Worker activation. The workflow fails,
but the candidate remains active; it does not roll back automatically. Triage
the failed GitHub Actions run and attempt. In the
`Record validated Draft candidate identity` step, record `target_sha`,
`build_run`, `attempt`, `bundle_digest` and `hero_asset_version`, then confirm
whether the Worker deploy step completed and inspect the failing GET status/body
comparison. If a repeat check is needed,
GET only `/draft`, `/draft/app.js`, `/draft/styles.css`, `/draft/draft-core.js`,
`/draft/heroes.js` and
`https://cdn.old-sparky.com/draft/heroes/<hero_asset_version>/abrams.webp`,
comparing each response with that candidate bundle. Never POST to
`/draft/api/rooms` or change Cloudflare state during triage.

Recover with a reviewed forward fix committed to `dev`. A fresh exact-SHA
`Platform security and build` success triggers the Draft workflow, which repeats
local candidate room acceptance, artifact validation, content-addressed asset
publication and CDN byte checks before activating the fixed Worker. There is no
manual Draft dispatch, direct Wrangler rollback or CLI deployment recovery for
this failure. Do not change Durable Object migrations to address a GET-smoke
discrepancy; keep all prior hero prefixes for cached clients and open rooms.

The candidate's local room exists only in the build runner's private temporary
Durable Object state. Candidate acceptance stops Wrangler and removes that exact
temporary tree before the build can pass; cleanup failure fails the build before
Cloudflare credentials are available. Release-runner temporary files expire
with the hosted job. Do not delete versioned R2 objects as smoke cleanup.
