# Public Draft edge boundary

- Status: Accepted
- Superseded in part: The completed-result URL decision is superseded by [Public Draft completion without result links](public-draft-completion-without-result-links.md).
- Date: 2026-09-04
- Owner: Platform maintainers

## Context

Old Sparky needs a public Deadlock picks/bans tool that is not part of a tournament, does not require an account and does not need durable history. The existing platform VPS is intentionally capacity-managed around the Next.js, FastAPI, PostgreSQL and Redis workloads, so adding long-lived realtime connections there would consume origin resources for a feature that has no persistence requirement.

The site already uses Cloudflare in front of `old-sparky.com` and delivers public media through the `R2 -> CDN -> browser` boundary.

## Decision

`https://old-sparky.com/draft*` is a separate deployment boundary served by Cloudflare rather than the Old Sparky VPS.

- The main Next.js site exposes `Драфты` immediately before `Инфо` and performs a full-document navigation to `/draft`.
- Draft does not render the platform SiteHeader, SiteFooter or authentication providers.
- Static Draft HTML/CSS/JavaScript is served with Cloudflare Static Assets.
- Solo drafts are browser-only.
- Each online room maps to one Cloudflare Durable Object and uses WebSocket Hibernation for realtime captain/spectator transport.
- Online rooms expose a waiting lobby where both connected captains claim their
  seats, can rename their own teams and confirm readiness before the first
  draft step starts.
- Room creation carries an explicitly validated team format, per-team ban
  template (0–3), first mover, finite timer (30/45/60/90 seconds) and complete pick/ban sequence. The
  template is editable: the resulting sequence is authoritative, with at most
  three bans per team and no gaps. A server-authoritative deadline
  automatically applies the first unused hero for the current pick or ban;
  timeout never pauses a room.
- The Durable Object stores only the small current room snapshot and captain credential hashes needed to resume a hibernated room. It does not keep draft history. Completed and expired rooms delete this state.
- New Solo drafts and online rooms load the current public game-assets roster. An online room pins that roster in its Durable Object snapshot and uses it for pick/ban validation and timeout picks, so reconnecting clients keep the same hero IDs and display names for the room's lifetime. If the game-assets API is unavailable, Draft uses its bundled roster; the Worker caches the last successful API roster for short periods. The roster may include a bounded ordered set of validated image variants. Draft tries each candidate once, then its bundled image and placeholder; old room snapshots with only the singular image remain supported, and image fallback does not change pick/ban state.
- The API hero catalog combines the primary deadlock.io source with the Deadlock API assets source for selectable released heroes and abilities. The existing forced home-content refresh checks the sources every 30 minutes, retains the last good supplemental records on request or payload failure, and removes heroes when a valid source record marks them unavailable.
- Draft does not use platform PostgreSQL, Redis, Celery or the VPS for room state and realtime transport. The Worker makes a bounded read-only request to the public FastAPI game-assets endpoint to refresh the hero roster.
- Hero thumbnails use the existing `cdn.old-sparky.com` R2/CDN boundary under an immutable Draft namespace.
- Completed drafts remain on their current room or Solo screen; Draft does not expose a `/draft/result` route, encode completed state into URL fragments or store result history. See [Public Draft completion without result links](public-draft-completion-without-result-links.md).
- Superseded by [Draft without advertising](public-draft-without-advertising.md). The original placement used the site's publisher outside the hero grid and irreversible-action controls.

## Consequences

- Draft traffic and idle realtime connections do not consume Old Sparky VPS CPU, database connections or Redis capacity.
- Active online rooms are intentionally ephemeral. A Cloudflare room expiry or incompatible deployment can invalidate an unfinished room.
- The room URL is public spectator identity, not mutation authority. Captain authority uses separate high-entropy secrets; the guest secret is transferred in a URL fragment and removed from the visible URL after the browser captures it.
- `/draft` is indexable, while ephemeral room/result routes are `noindex`.
- Cloudflare Worker/Durable Object deployment requires operator-managed Cloudflare credentials in the release workflow; secrets are never committed to Git.
- The secret-free Draft builder inventories and hashes the pinned Wrangler runtime before handoff. Artifact upload includes nested hidden files from that inventory; the publisher rejects any missing or extra member before using credentials. GitHub artifact download normalizes file permissions, so the publisher restores executable mode only on four exact, digest-verified workerd/esbuild paths after validating the complete runtime.
- Mutable Draft UI assets use `no-store` cache headers; the Worker does not expose the Static Assets subrequest's `CF-Cache-Status` or `Age` as outer-response cache evidence. It keeps that subrequest diagnostic under `X-Old-Sparky-Draft-Asset-Cache-Status`, and the release smoke-check compares live mutable asset bytes with the just-built artifact.
- Hero thumbnails use immutable R2 keys under `draft/heroes/<asset-set-sha256>/`, where the prefix hashes the sorted generated WebP filenames and their byte digests. Each candidate bundle emits that same digest in its fallback roster. The release workflow checks all uploaded candidate objects through the CDN before Worker activation and retains older prefixes for existing room rosters and cached clients.
- Before any Cloudflare write, the release workflow runs the exact packaged Worker, Static Assets and Durable Object binding through the pinned local Wrangler runtime with a disposable room acceptance. After Worker activation, its smoke checks use GET only.
- A failed post-activation GET smoke fails the workflow but leaves the activated Worker in place. Recovery is a reviewed forward fix on `dev` through a fresh exact-SHA Security run and the full prepublication gates; there is no automatic rollback or direct CLI recovery. Triage uses the workflow's target SHA, build run/attempt, bundle digest and hero asset version. Do not delete prior immutable hero prefixes or change Durable Object migrations for a GET-smoke discrepancy.
