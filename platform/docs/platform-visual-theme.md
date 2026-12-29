# Platform visual theme

- Status: Active reference
- Owner: Platform web
- Last reviewed: 2026-12-27

## Ownership

- `app/globals.css` owns structure and fallback geometry.
- `app/theme-modern.css` owns semantic tokens and active presentation; it is
  imported after `globals.css`.
- Components own semantics and interaction, not page-specific theme colors.
- Russian UI text belongs in `lib/i18n.ts`.

Use `--ui-*` tokens for canvas, surfaces, actions, state, content, radius and
shadow. The old `--gold`, `--bg-*` and `--text-*` mapping is retained only as a
compatibility layer while structural CSS still consumes it.

## Visual rules

- Deep navy canvas, cold layered surfaces, violet primary actions, teal
  secondary state and restrained semantic status colors.
- Borders separate controls or independent surfaces; decorative frames and
  nested boxes are avoided.
- Non-clickable cards have no hover transform, cursor or state that suggests an
  action.
- Focus remains keyboard-visible; headings are semantic and decorative icons,
  arrows/numbers are hidden from assistive technology.
- Layouts are fluid and bounded by the shared main width. Responsive rules
  apply at every owned viewport: desktop (1440 px), wide (1300 px), tablet
  (820 px) and mobile (Pixel 5). No responsive route may create horizontal
  overflow at any of those viewports.
- Desktop-only regressions are a separate ownership case: the explicit
  desktop-only spec list runs in the `desktop` project only. It is not evidence
  that those cases are responsive coverage; responsive specs remain owned by
  the full viewport matrix.

## Tournament creation

The [creation form](../apps/platform_web/components/tournaments/create-tournament-form.tsx)
owns its responsive grid and the
[ticket](../apps/platform_web/components/tournaments/create-tournament-ticket.tsx)
owns its container queries. Keep the editor unboxed, with a left tab list
and a persistent preview and submit action on desktop. Tabs move above
the editor below 1080 px and the preview follows it below 760 px.

A single clock drives both countdown buttons. Pause and resume apply to
both. Crop the prepared profile image inside a circular frame and keep
the decorative seal outside the clip. Align the two edge cutouts with
the dashed horizontal line above the counters. Catalog cards keep their
own layout and interaction.

## Home page geometry

- The home hero uses one responsive `--home-hero-space` for title top offset,
  subtitle-to-actions distance and actions-to-hero-bottom distance. A geometry
  test allows at most one CSS pixel of rounding difference.
- The tournament path is three text-only panels: `104px` high on desktop/tablet
  and `94px` on phones. Numbers are unframed text on the panel background;
  arrows point right on desktop and down in the one-column layout.
- Patch, video and social groups share the main left/right edges and equal
  inter-group spacing. Source images must decode before visual capture.
- The background image is loaded once on `body`; the hero adds gradients only.

## Patch detail loading

The loading subtitle stays visible and the skeleton announces its status.
Above 520 px, the subtitle fits the same hero height as a single-line patch
title. Long titles can wrap. The skeleton reserves the viewport below the
header and hero, leaving the main padding to keep the footer shadow below the
fold. The [renderer test](../apps/platform_web/tests/smoke/patch-detail-renderer.spec.ts)
holds a fixture response to check the footer and compare the main content
position before and after the article loads.

## Shared assets and media

- Brand, background, patch cover and tournament templates use versioned shared
  WebP URLs. Replace bytes only with a new immutable URL/revision.
- Custom media uses prepared descriptors and existing fallbacks; components do
  not invent direct R2/S3 URLs.
- Next image optimization remains disabled for allowlisted editorial/prepared
  external assets until its native dependency boundary is deliberately
  revisited.

## Verification

```bash
cd /root/old_sparky/platform
tools/platform_run_quiet.sh "web typecheck" -- \
  tools/platform_web_npm.sh --prefix apps/platform_web run typecheck
tools/platform_run_quiet.sh "web lint" -- \
  tools/platform_web_npm.sh --prefix apps/platform_web run lint
tools/platform_run_quiet.sh "web build" -- \
  tools/platform_web_npm.sh --prefix apps/platform_web run build
tools/platform_run_quiet.sh "web hermetic" -- \
  tools/platform_verify.py web-hermetic
```

The [responsive and desktop-only project ownership](../apps/platform_web/playwright.config.ts)
is executable: run responsive scenarios at every configured viewport, while
desktop-only scenarios run only in `desktop`. The hermetic runner's
[single-build sequential process boundary](../tools/platform_web_hermetic.sh)
also runs the source-only contract without a `webServer`, then starts fresh
smoke and participant processes without ambient-server reuse. Inspect desktop
and mobile screenshots after fonts, lazy images and CSS backgrounds load. Check
overflow, clipping, text contrast, focus, loading/error/empty/disabled states
and control sizing separately from decoration.

Fast style rollback removes the `theme-modern.css` import and rebuilds, but a
production rollback normally switches the complete previous release so code
and assets remain paired.

References: [WCAG contrast](https://www.w3.org/WAI/WCAG21/Understanding/contrast-minimum),
[Material color roles](https://developer.android.com/design/ui/wear/guides/styles/color/roles-tokens).
