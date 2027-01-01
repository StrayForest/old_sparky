# Platform visual theme

- Status: Active reference
- Owner: Platform web
- Last reviewed: 2026-12-31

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
- Use square corners for surfaces, controls, badges and selection marks at
  every viewport, including focus and active states. Keep all three
  `--ui-radius-*` tokens at zero. Preserve avatar crops, icon artwork, dots,
  loading rings and ticket cutouts.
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

## Tournament catalog

Keep the filter strip, loading and empty states on the page canvas. Wrap the
filters to the available width. Use the same [ticket](../apps/platform_web/components/tournaments/create-tournament-ticket.tsx)
as the creation preview for all tournaments, including test fixtures. Each
catalog ticket is one keyboard-focusable link with passive countdowns,
the title and date over the artwork, one line of rank icons and a counter
strip for teams and registrations. Expose lifecycle status in the filter.

## Tournament bracket

Keep the tournament title, date, organizer and participant status above
Overview, Teams, Bracket and Rules. Show the tabs and mini-map in the left
rail from 1080 px. On narrower screens, use horizontal tabs and open the
map from the zoom toolbar. Keep the four stage choices, selected stage
details and tournament conditions together on Overview. Align each time
with its stage title. Label the team capacity “Макс. команд” until teams
form, then show the actual count under “Команды”. Keep the two intermediate
match formats text-only. Explain elimination and series lengths in Rules,
without repeating them in the match-start step.
Show up to five overlapping circular registration avatars beside the count
and an ellipsis when more players have registered. Open the registration
and withdrawal dialogs over the tournament. Escape and Back dismiss either
dialog and return focus to the action.

Use the workspace's current team and reserve status for personal badges
and shortcuts. An explicit null team hides them even when the player still
appears in a historical lineup. Keep the roster visible to authorized viewers.
Players whose team lost retain their shortcuts while the workspace names
their team. Infer membership from the roster only for legacy responses
that omit the team field.

Use the [board](../apps/platform_web/components/bracket/bracket-board.tsx)
in the Bracket tab for both viewing and management. On direct entry and
reload, show a single server-rendered board and hydrate it in place with
the tournament shell. Keep edits disabled until the board is interactive.
Align the round labels and format badges with their columns. Center a fitting
tree between the round labels and zoom toolbar. Center the selected branch
in taller trees. Connect the match frames at each zoom level. Keep search and manager actions above
the canvas, zoom and round navigation below. Limit scrolling to the canvas
or the relevant list and preserve the controls in expanded view.

Show a pencil immediately after the round name or match time (after the match
number when unscheduled) in scheduling mode. In scoring mode use the status
corner and edit the points in the team rows. Keep confirmation and cancellation
beside the fields. Pressing the active mode button exits editing. If an
edit or its refresh returns 401 or 403, discard the draft immediately,
remove both manager modes and show an access error. Keep editing disabled
even if the private bracket cannot be refreshed. On a revision conflict,
retain the draft only while the refreshed permissions permit that edit.

The separate match view is read-only. “К сетке” restores the previous pan, zoom and
expanded state. “В сетке” centers the opened match in the same display
mode. Keep the score between the two team crests. Link each crest
directly to its roster, show the reserve separately and offer a
return to the originating match. Align names, ranks, up to three square hero
portraits and roles in the same columns for starters and reserves. Keep
Carry and Semi-Carry in the first row, Support and Semi-Support in the
second. Leave unused positions empty. On narrow screens place portraits
and roles below the name and rank. Opening the [profile card](../apps/platform_web/components/profile/editor/player-card.tsx)
hides the lineup's portraits and roles while keeping names and ranks aligned.
Place the card beside the lineup or above it on narrow screens. Reserve space while reading
the selected profile and honor reduced motion when revealing it.
Filtering the directory closes the player card and shows only a
matching roster. An empty result clears both. On phones, switch between
the searchable team list and the selected roster to leave room for
the card. See the
[tournament contract](product-reference.md#tournament-contract) for capabilities
and data access.

Show three independent format choices in creation and the corresponding
values on tournament detail. New tournaments start with BO1 before the
semifinals, BO3 in the semifinals and BO5 in the final.

## Player profile and tournament creation

Keep the signed-in player's circular avatar at the right edge of the
header. Align the [account menu](../apps/platform_web/components/layout/profile-menu.tsx)
to that edge, pair each action with its icon and separate sign-out visually.
Keep the Support heading visible below the sticky header on anchor navigation.

Both editors use [EditorTabs](../apps/platform_web/components/editor/editor-tabs.tsx)
and the [shared grid](../apps/platform_web/components/editor/editor-workspace.css)
for keyboard navigation, section summaries, column widths, field labels and
typography. Keep the center column unboxed. Align its first label with the
preview heading. Tabs move above the editor below 1080 px and the preview
follows it below 760 px. Match the Instructions headings to the tab label
size at every breakpoint. Use fills and checkmarks for selection in the
gameplay and hero pickers, teammate controls and all five creation tabs.
Keep controls unframed and keyboard focus visible.

The [profile editor](../apps/platform_web/components/profile/editor/profile-editor.tsx)
keeps the player card visible on desktop. Overlay the circular avatar,
nickname and region on the card background. Recommend 1200 × 240 px for
uploads. Keep the team avatar separate. Give each contact a fixed-height
row at every breakpoint. Ellipsize long handles and put the handle and copy
icon inside the same [copy button](../apps/platform_web/components/editor/copy-button.tsx)
used for invite codes. Empty and hidden contacts have no copy action.

Keep subrank and hours side by side. Place pencils beside personal values
and team name, selecting the existing text in place. Expand teammates and
account security forms inline. Keep chosen roles and portraits visible when
collapsed. While editing a teammate or reserve, apply the active tab's
violet fade across the summary row only. Keep the accent bar exclusive
to the tabs. Warn before leaving with pending or failed changes. The
[profile editor rules](product-reference.md#account-and-access) define
when edits are confirmed and how sign-out handles unsaved changes.

The [creation form](../apps/platform_web/components/tournaments/create-tournament-form.tsx)
keeps the preview and submit action persistent on desktop. The
[ticket](../apps/platform_web/components/tournaments/create-tournament-ticket.tsx)
owns its container queries. Keep its serrated edges and cutouts unframed.
Align its top edge with the name input.

A single clock drives both countdown buttons. Pause and resume apply to
both. Crop the prepared profile image inside a circular frame and keep
the decorative seal outside the clip. Align the two edge cutouts with
the top edge of the counter strip. Only the creation preview has pause
and resume controls.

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

Run the [web gates](test-suite-governance.md#web-hermetic-ownership) from
`platform/` in a [task scratch copy](agent-token-efficiency.md#close-task-owned-generated-artifacts)
with the project dependencies installed.

```bash
tools/platform_run_quiet.sh "web quality" -- .venv_platform/bin/python tools/platform_verify.py web-quality
tools/platform_run_quiet.sh "web hermetic" -- .venv_platform/bin/python tools/platform_verify.py web-hermetic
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
