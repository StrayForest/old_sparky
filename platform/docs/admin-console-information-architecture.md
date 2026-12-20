# Admin console information architecture

- Status: Active design reference
- Owner: Platform web
- Last reviewed: 2026-11-23

## Product objective

`/platform-ops` is an internal operations product for answering three
questions quickly:

1. Is the platform healthy and growing?
2. Which user, tournament or match needs an operator decision now?
3. What exact, auditable action can the operator take on that resource?

The console is not a second public product and is not a generic database CRUD
surface. Authentication, application RBAC and the existing `/admin` API remain
the security boundary.

## Design audit

The previous UI had four structural problems:

- Monitoring, resource management, preprod cleanup and recovery controls were
  presented as one long surface.
- The dashboard promoted implementation state such as roster assignment into
  top-level metrics without explaining the business consequence.
- User deletion lived outside the user management context, so the operator
  could not discover it while inspecting a user.
- Important actions were hidden behind dense inspector panels with inconsistent
  hierarchy, terminology and visual weight.

The replacement uses a persistent scope/navigation shell, a business-first
overview, resource tables with search and filters, and a detail view that owns
actions for the selected resource.

This follows established dashboard patterns: Stripe puts business analytics
and shortcuts in Home, Vercel separates team/project scope and keeps common
operational areas in navigation, and Shopify treats analytics as a
time-comparable dashboard of configurable metrics. References:

- <https://docs.stripe.com/dashboard/basics>
- <https://vercel.com/academy/optimize-your-vercel-account/tour-the-dashboard>
- <https://help.shopify.com/en/manual/reports-and-analytics/shopify-reports/overview-dashboard>

## Information architecture

### Overview

The default screen is a decision dashboard, not a database summary.

- `North-star strip`: active users, player-profile activation, active
  tournaments and tournament completion.
- `Attention queue`: server-selected tournaments with operational risks and
  informational visibility context. Critical operational reasons sort first;
  invite-only visibility alone is labelled for information. Each row links to
  the tournament detail.
- `Player distribution`: all Deadlock profiles by rank and active tournament
  participants by rank. Counts and percentages answer who the product serves.
- `Funnel`: users → player profiles → Deadlock profiles → tournament
  participants. The funnel exposes activation gaps rather than roster internals.
- `Engagement`: new users, tournament registrations, tournaments and matches
  created over the available activity window.
- `Trust and access`: verified accounts, Steam-linked accounts, account states
  and a direct path to recent audit activity.

The dashboard does not show team assignment as a headline KPI. Assignment is an
implementation and tournament-operations detail, visible only in a tournament
detail when it affects a roster decision.

### Users

Users is the owner of account-level actions and support investigation.

- Search by display name, email or ID.
- Table columns: user, Steam identity state, account state, role and creation
  date.
- Detail view: identity, Steam/password state, roles, tournament credits and
  account actions. Rank distribution and tournament activity live in Analytics
  and the tournament workspace respectively.
- User deletion is in the selected user detail under a collapsed danger zone.
  It is superadmin-only, requires exact confirmation and a reason, and is never
  presented as a global toolbar action.

### Tournaments

Tournaments is the owner of lifecycle and incident operations.

- Search and filter by lifecycle, visibility and attention state.
- Table columns: tournament, lifecycle, participants, match progress and
  attention reason.
- Detail view tabs:
  - `Summary`: lifecycle, organizer, schedule, participant and match outcome.
  - `Roster`: current authoritative team state and safe domain commands.
  - `Bracket`: stable team identity, current match counts and a link to the
    public bracket.
  - `Recovery`: status/visibility override and deletion, only when the server
    capability model allows it.
- Audit evidence is available from the separate global Audit surface; tournament
  detail does not have an Audit tab.
- No automatic bracket regeneration or silent result reset is offered by the
  UI.

### Manual testing

Manual testing is a separate admin-only navigation item for creating, resuming
and cleaning up explicitly marked test tournaments. It shows the registration
link and code, active real participants, fake participants, ready counts,
required team slots and server-provided stage actions/blockers. Registration
opens immediately. The test assignment includes every active real registrant
even when they have not voted ready; their persisted readiness answers remain
unchanged. The backend owns this guarantee and the synthetic fixture boundary.
Fake accounts are capped at 50 per session. Cleanup requires the exact test
tournament name and removes only fixture-owned records; real accounts are never
part of this cleanup action.

### Analytics

Analytics is a deeper read-only view for product decisions. It reuses the
overview snapshot and does not create a new analytics database in the frontend
phase.

- User activation and verification.
- Deadlock rank mix and profile coverage.
- Tournament demand and completion.
- Match throughput and completion.
- Workflow/automation reliability, separated from product KPIs.
- Audit and recent activity windows.

Historical retention beyond the source tables and audit/activity window is a
separate data-platform decision. It must not be faked by treating mutable
`updated_at` values as event history.

### Audit log

Audit is a searchable evidence surface, not an action surface.

- Filter by actor, action, resource type and time window.
- Show compact before/after context first.
- Keep raw structured payload available in the detail view.
- Link resource identifiers back to Users or Tournaments when the target is
  known.

### Preprod and recovery

Preprod cleanup remains isolated from production operations. The section shows
test-run status, fixture volume and report metrics; cleanup is a clearly
labelled superadmin action with exact confirmation and audit reason.

## Business metric definitions

The first release uses metrics that can be derived from authoritative current
tables without adding write load or a new event pipeline:

| Metric | Business question | Source |
| --- | --- | --- |
| Active users | How many accounts are usable now? | `users.status` |
| Verified users | How much account activation is complete? | `users.email_verified_at` |
| Steam-linked users | How much of the audience is connected to the game identity? | `external_identities` |
| Player-profile activation | How many users are ready to be represented in the product? | `player_profiles`, `deadlock_profiles` |
| Rank distribution | Which skill segments does the product serve? | `deadlock_profiles.rank` |
| Active participant rank mix | Which skill segments are currently entering tournaments? | active participants joined to `deadlock_profiles` |
| Active tournaments | How much current demand is in flight? | `tournaments.status` |
| Tournament completion | Does a created competition reach a result? | tournament and match status |
| Match completion | Is competition progressing or stuck? | `tournament_matches.status` |
| Automation failures | Is the platform creating operator/support cost? | tournament automation failure fields |
| Recent activity | Is usage and supply changing over time? | bounded created-at activity and audit events |

Counts such as `assigned_participants` and `rostered_members_total` remain
available to the tournament operations view because they help resolve a roster
incident. They are not presented as product-health KPIs.

## Interaction and permission rules

- Every page has a stable scope in the sidebar and a visible page title.
- Every table supports loading, empty, error, retry and no-result states.
- Selecting a row opens its detail context; actions are not detached from the
  selected resource.
- The UI renders server-provided capabilities and never infers authorization
  from a partial client object.
- Destructive actions are placed at the bottom of the resource detail, require
  explicit confirmation and preserve existing reason/audit requirements.
- Mutation failures show the server's domain error. The UI does not silently
  retry a mutation on a newer state.
- Desktop uses a two-column list/detail workspace; mobile switches to a single
  column with an explicit back-to-list control.

## Admin workspace state and task flows

The overview attention queue and the Tournaments attention filter use the
same server query, `GET /admin/tournaments?attention=true`, with its real
pagination headers. The server owns the predicate and total. The overview
must not rebuild the queue by filtering a separately loaded default page.
The empty state appears only when the response total is zero; an attention item
outside the first page still contributes to the total and can be opened from
the paged list. The filter includes every resource selected by the server
predicate, including invite-only tournaments. Informational invite-only rows
remain visible when the critical count is zero; the UI labels that reason and
does not present it as an operational incident.

Admin sections load independently. A failed overview, users, tournaments,
audit, or preprod request shows its own error and retry control; another
section remains usable. Section data is fetched when needed and has its own
request cancellation and stale-response guard. Refreshing one section does
not replace an unrelated section's error or clear its selected record.

Users, tournaments, audit events, and preprod runs use server filtering and
pagination. Counts come from the server total, never from the currently loaded
page. User filters include ID search, account status, and access role. Audit
filters include free-text search, actor, date range, action, and resource.
Audit detail presents a readable, redacted before/after summary and a link to
the known resource. An actor whose account no longer exists is labelled
`Удалённый пользователь`; missing actor data is not mislabelled as a system
event. Export applies the currently selected server filters and uses the same
redaction rules as the detail view. It must not include credentials,
session material, or unrelated personal fields.

Preprod cleanup shows a server preview for the exact selected run or all-run
scope before enabling confirmation. The preview names the object categories
and exact counts that will be removed, plus the exact run markers in scope; the
cleanup request is bound to that preview and is rejected if the scope has
changed. The operator then confirms the scope-specific phrase and supplies an
audit reason.

Tournament detail keeps participant lifecycle separate from team placement.
`Участники` owns adding an existing account, removing a participant, and
changing a participant status using the transitions and capabilities returned
by the server. `Состав` continues to own team and slot assignment. Participant
rows show tournament-participation ban state. Account-level ban and unban
controls live in the selected user detail, require a reason, show the
authoritative result, and expose only server-authorized actions. A ban blocks
future participation through the API; the UI does not claim that existing
locked rosters or matches were rewritten.

The admin-role action names the exact account and the role transition before
the operator confirms it. Confirmation and reason input remain in keyboard
tab order, and success identifies the affected account. Role permissions still
come from the server and are not inferred from the current user list.

The URL stores the active section and stable technical resource identifiers
needed to reopen a selected tournament, participant, user, audit event, or
preprod run after reload. Names, email addresses, search text, tokens, and
reason text never enter the URL. Tournament status, visibility, and attention
filters may be restored from the URL; user and audit search terms stay in
section state. A selected record must be fetched by its identifier even when
it is outside the visible list page. Browser Back returns to the prior
selection or section; on mobile, each detail view has an explicit
`Назад к списку` control.

Mobile navigation keeps Russian labels visible beside icons and remains
horizontally scrollable without clipping its focus indicator. Tables use
semantic controls for row selection and actions, preserve visible keyboard
focus, and do not rely on an unlabelled clickable row. Forms keep labels and
buttons in a logical tab order. User-facing operator terminology is Russian
and consistent: `Участники` means registered tournament participants;
`Состав команд` means team and slot placement; `Бан на участие` means a global restriction
on future tournament participation.

No service-health metric or status is shown unless a reliable backend source
provides it. Missing service data is omitted rather than replaced by a
fabricated healthy or failing state.

### UX decision scores

Scores use a 1–10 scale. The columns measure operator value, protection from
error, and desktop/mobile usability. Each decision meets the requested 8/10
threshold in all three dimensions.

| Decision | Value | Error protection | Desktop/mobile | Rationale |
| --- | ---: | ---: | ---: | --- |
| Server-owned attention queue and total | 9 | 9 | 8.5 | A single predicate fixes contradictory counts and empty state; page links lead directly to the filtered queue. |
| Independent section loading and retry | 9 | 9 | 8.5 | A local failure cannot hide unrelated operator work; separate loading states remain legible on narrow screens. |
| URL-safe selection and Back behavior | 8.5 | 9 | 9 | Stable identifiers survive reload and deep links; private search text stays out of URLs and referrers. |
| Server-paged user search and filters | 9 | 9 | 8.5 | ID lookup and true totals make large accounts discoverable without client-side role/status guesses. |
| Filtered audit, resource links, and redacted export | 9 | 9.5 | 8 | Evidence can be found and followed to its resource while export stays bounded to the chosen query and redaction rules. |
| Preview-bound preprod cleanup | 9 | 10 | 8 | Operators see exact scope before destructive work; the preview cannot silently expand before confirmation. |
| Participant lifecycle and global ban controls | 9 | 9.5 | 8.5 | Registration/status changes stay distinct from team assignment; global restrictions are visible and reasoned. |
| Explicit admin-role confirmation | 8.5 | 9.5 | 8.5 | Naming the account and privilege transition before confirmation prevents a mistaken high-impact role change. |
| Visible mobile labels and keyboard operation | 8.5 | 9 | 9 | Labels reduce icon ambiguity, and focus/semantic controls keep table and form actions reachable without a pointer. |

## Data and performance boundary

The analytics read model is a bounded, read-only aggregation over PostgreSQL.
It does not mutate workflow rows, assignment snapshots, Redis projections or
audit data. Existing list pagination, request cancellation and capability DTOs
remain the performance and correctness boundaries for operational screens.

If product decisions later require cohort retention, conversion by date or
historical rank movement, add a reviewed event/analytics owner rather than
expanding this page with expensive unbounded queries.
