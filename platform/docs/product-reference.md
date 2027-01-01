# Platform product reference

- Status: Active reference
- Owner: Platform API and web
- Last reviewed: 2026-12-31

## Public surface

- `/`: tournament steps, official Deadlock patches, Old Sparky videos and
  community links;
- `/tournaments`: public catalog, filters and private invite activation;
- `/info`: player guide, rules, FAQ and the only public support contact form;
- `/privacy` and `/terms`: current public legal documents;
- `/platform-ops`: Cloudflare Access/MFA-protected and application-protected
  admin UI; application RBAC remains authoritative.

The tournament catalog loads nine cards at a time. Public, personal and
visible test tournaments use the [creation ticket](platform-visual-theme.md#tournament-catalog)
with actual registration totals. The first cards are
readable before the browser enables search, filters, sorting and reset.
Changing the sort or filters starts a fresh list. Registration and start
countdowns catch up when the player scrolls back to a card or returns to
the tab.

The product UI is Russian-only. The support recipient is backend configuration:
its address must not appear in HTML, metadata, `security.txt`, RSC payloads or
client bundles. `/.well-known/security.txt` points to the HTTPS support form.

The site and [public Draft](adr/public-draft-without-advertising.md) serve no
advertisements. Neither surface loads advertising scripts or asks visitors for
advertising consent. Session cookies and request protections remain in use.

## Standalone Draft

The [public Draft tool](../apps/platform_draft/README.md) at `/draft` starts
with Frost on the left and Rain on the right. Every screen shows the inline
OLD SPARKY DRAFT wordmark and a «← На Old Sparky» link to the main site.
The wordmark and return link align with the left and right edges of the
Draft workspace at every screen size.
In setup and in the lobby each team panel selects a portrait, square,
landscape or wide illustration to match its shape. The artwork scales
proportionally to fill the panel.
Setup offers Standard and Solo.
Expand the turn order to swap two numbered positions or edit a team's cells.
Click an empty cell once for a pick or twice for a ban, within the row's
quotas. Reset restores the template for the selected rules.

In Standard mode the host copies the opposing captain's invitation in the
lobby. Each captain can edit only their own name until confirming readiness.
Both captains must be connected and ready to start. During a turn,
«Пригласить зрителей» copies the public room URL without the captain's
invitation fragment. Spectators cannot make selections. Solo controls both
sides in one browser without invitation links.

Search highlights matching names with a brighter card border and slightly
desaturates the other portraits. All heroes keep their positions and
selection states, even when there are no matches. Clearing the search
restores the original colors.

Select a hero and then confirm the current pick or ban. Completion shows
the two lineups and every turn in order on the same screen. «Новый драфт»
returns to setup. There is no separate result URL or result history.

## Account and access

- Registration creates an ordinary active player flow and never grants admin
  roles. Email verification and password reset use six-digit, ten-minute,
  one-time codes.
- Sessions use a Secure, HttpOnly, host-only `__Host-` cookie with SameSite Lax.
  Unsafe cookie requests require same-origin evidence and a CSRF token.
  Focusing or moving the pointer over an enabled Ready Check button can
  fetch the token in advance. Only activating the button submits a vote.
  The action shares any pending token request. Clearing the session cancels
  that request and discards the cached token. A delayed `401` from the
  previous session cannot clear the new session.
- The signed-in player's avatar opens a menu with the player profile,
  tournament creation, support and sign-out, in that order. The admin
  shortcut remains separate and requires an admin or superadmin role.
  The profile link opens Game Data. The `tab` query selects the active
  section, including during Back and Forward navigation.
  Signing out from any profile tab waits up to eight seconds for confirmed
  edits to save. On failure or timeout, the player can retry saving or
  explicitly sign out without saving. Security contains the email, Steam
  and password controls.
- The signed-in player owns the profile, password, media and captain
  preferences. Personal text and team name changes preview immediately.
  Enter or a click outside the input confirms the text. Escape discards it.
  Typing, switching windows and leaving the page never confirm a draft.
  Game, teammate and visibility changes autosave after a pause. Each queue
  serializes confirmed changes and offers a retry after a failed write.
  Writes from an editor opened for another account fail with HTTP 409.
- The profile’s Instructions tab (`/profile/me?tab=instructions`) explains
  when gameplay data is fixed, captain preferences, contact visibility and
  substitutions. All topics start collapsed each time the tab opens and
  expand independently. The shortcuts lead to captain probability below
  roles in Game Data, team preferences in Captain and contact settings in
  Personal Data. Following them changes no settings.
- The player card starts with the site's default artwork. In Personal Data,
  the trash button is the only control for removing the card background.
  Removing either the default or an uploaded background leaves a plain
  backdrop across reloads until a replacement is ready.
- Account actions open inline. Linking an email requires a code. Changing it
  also requires the current password. Adding a first password uses the linked
  email and the password recovery flow. Steam linking redirects to Steam and
  unlinking requires server permission and confirmation. New-password
  confirmation is an independent browser field. Only the password manager
  may fill both fields.
- The player card shows the first three heroes in selection order. Portraits
  fill square slots without stretching. Empty slots keep the same size.
  The API accepts existing pools of up to twelve heroes. Profile and teammate choices
  accept all 44 bundled heroes alongside live catalog additions, including
  during partial catalog refreshes.
  The captain's team avatar and optional 15-character name are separate from
  the player's avatar and nickname. Six profile slots hold choices for five
  teammates and one reserve, with up to four roles and five heroes per slot.
- Discord and Telegram visibility default to on independently. Clicking a
  handle's visibility switch during editing saves the confirmed handle and
  its new visibility together in one request, including on retry. A public or
  tournament card returns a handle only when provided and enabled. A hidden
  or empty handle returns null. Only the account owner can read hidden values
  or the switches. Anonymous profiles include region and exclude account and
  contact email, SteamID and Steam-link state. Any future public email field
  requires separate opt-in.
- Organizer scope applies only to owned tournaments. Admin and superadmin
  checks remain application-side even when Cloudflare Access is enabled.
- Admin roster operations are intent-specific: the control center separates
  roster correction from lifecycle, role, and destructive cleanup policies;
  each operation rechecks application RBAC and the tournament workflow state.
- Global tournament participation bans are limited to admin and superadmin
  operations. They leave the account active and keep the reason in admin-only
  responses. Self-service and organizer/admin admission, restoration to an
  active participant status, Ready Check votes, captain responses and automatic
  roster candidates all recheck the ban in PostgreSQL.

The detailed anonymous/user/organizer/admin/superadmin matrix and known
exceptions live in the [security audit](application-security-audit.md).

## Admin operations

- `GET /api/v1/admin/users` searches by account ID, display name or email and
  applies status, role and tournament-ban filters on the server before
  pagination. Its total and page headers describe the filtered result set;
  `GET /api/v1/admin/users/{user_id}` hydrates a deep-linked account outside
  the current page. The API returns role-change capability from the caller's
  current admin scope.
- Tournament bans are distinct from account suspension. GET, POST and DELETE
  under `/api/v1/admin/users/{user_id}/tournament-ban` expose a server-owned
  preview and apply or clear a ban. An admin previews affected active
  tournament participations, then applies or clears a ban using the same
  preview token and explicit confirmation. A changed impact returns a conflict
  and requires a fresh preview. The ban records its reason, time and actor;
  the user list exposes only whether the ban is active. Ban capability DTOs
  retain `blocked_reason` for compatibility and add `blocked_reason_code`;
  structured mutation errors use `tournament_ban_confirmation_required`,
  `tournament_ban_preview_stale`, `tournament_ban_already_active`,
  `tournament_ban_not_active` and `invalid_tournament_ban_reason`.
- `GET /api/v1/admin/audit-logs` searches and filters the full persisted
  history before pagination, and `GET /api/v1/admin/audit-logs/{audit_id}`
  supports a direct event-ID lookup. Actor attribution is
  `user`, `deleted_user`, `system` or `unknown`: deleting a user retains the
  deleted-user category without retaining their ID or contact fields, and
  legacy events with no author evidence remain unknown. Server-generated CSV
  and JSON exports apply the current filters, omit contact and credential
  fields, and cap exports at 10,000 rows. Export uses
  `GET /api/v1/admin/audit-logs/export?format=csv|json` with the same filters.
- `GET /api/v1/admin/tournaments?attention=true` includes private visibility as an
  informational item. Unfinished matches, automation failures, lifecycle
  mismatches and completed tournaments without matches are critical signals;
  the server returns each row's severity and reasons and sorts critical items
  first. Analytics exposes separate queue and critical totals.
- Preprod cleanup is separate from manual tournament fixtures. An admin
  previews through `POST /api/v1/admin/preprod-test-runs/cleanup/preview`; a
  superadmin submits cleanup through `POST
  /api/v1/admin/preprod-test-runs/cleanup` or
  `POST /api/v1/admin/preprod-test-runs/{marker}/cleanup`. The preview binds
  the exact selected-run or all-runs scope, including run markers and
  affected-object counts. Cleanup requires a scope-bound fingerprint, a
  reason, and a distinct confirmation phrase for one run or all runs. Changed
  scope, active runs, malformed or incomplete identity inventories,
  fixture-owned data, and synthetic users with memberships in tournaments
  outside the selected scope block the operation.
- User deletion refuses accounts with participant or team-member history in a
  tournament that has a locked roster or matches. The tournament's lifecycle
  deletion path must remove that history first; ordinary unlocked, unmatched
  registration rows retain the existing account-deletion behavior.

## Tournament contract

- Signed-in players create private tournaments within the monthly allowance
  or with private credits. Public creation requires explicit permission,
  public credits or an admin role.
- `/tournaments/new` keeps a single draft across five sections. The title
  starts with an ASCII letter or digit and contains 3–25 characters. Typing
  and pasting preserve the API's allowed punctuation and spaces. The optional
  description uses the existing 200-character budget, including newlines.
  The editor normalizes CRLF, splits lines after 70 characters and keeps
  at most 10 lines, counting blank lines. Submission trims outer whitespace.
- Manual registration limits are integers from 1 to 99,999. Unlimited
  registrations use 999,999,999. Team counts round up to powers of two
  from 2 through 8,192, shown as “Без лимита” at the upper bound in the
  creation preview. After local validation the form prepares the CSRF
  token while checking the invite code. It submits once, then uploads a
  custom cover. Retrying an unsuccessful upload uses the created tournament
  and the same file.
- A tournament occupies whole calendar days in `Europe/Moscow`, from the
  local date of the timezone-aware `starts_at` through `ends_on` inclusive.
  Supply the end as `YYYY-MM-DD`. It requires a start and cannot precede
  the start day. Omitting it at creation means one day. The same rule covers
  older records with a start only. An unscheduled tournament blocks every
  date while its roster commitments are active.
- Admins can reschedule when reopening registration with a complete future
  schedule and an unlocked roster. Omitting `ends_on` on a move preserves
  the previous calendar duration. A conflict with another active roster
  rejects the change atomically.
- A player may register and answer Ready Check even with an overlapping
  commitment. The workspace warns the affected player. Registration,
  a yes vote and captain candidacy reserve no dates. Only a locked roster
  commits the player. A second roster can start the day after the first
  ends, even if the first tournament is still in progress.
- Registration is solo and uses current profile data, rank/capacity rules and
  the invite code supplied for private tournaments. A valid nonrevoked,
  nonexpired code is an unlimited, non-consuming bearer read capability for
  the private summary, workspace, participant roster, matches and bracket
  GETs. It creates no account, access record, claim, membership or participant
  row; joining remains an authenticated write with its own workflow checks.
- Registration and withdrawal each open a confirmation dialog with the
  tournament name, start time when scheduled, the signed-in player's current
  card and action buttons. The participation rules explain Ready Check outside
  the dialogs. Only confirmation submits the action.
  Where participant reads are allowed, the tournament header shows the first
  five active registrations ordered by creation time and ID. The detail
  and bracket board workspaces supply their IDs and avatar URLs
  in `registration_preview` even with a zero participant page size. A sixth
  row lets the current player withdraw from those five without another read.
  A successful withdrawal removes that avatar and promotes the next player.
  The preview grants no access to player cards.
- The bearer capability is a closed API allowlist. It never authorizes profile
  reads, invite management, Ready Check/captain/assignment workflow reads, or
  any POST, PATCH or DELETE. The separate legacy `POST
  /api/v1/tournaments/invites/claim` is only a read-only compatibility
  envelope for body-code lookup; it does not create access, consume a use or
  create membership, and it does not expand the bearer allowlist. Retained
  inactive participants may use the five allowlisted reads with a valid code
  but remain denied on all other private tournament surfaces. Closed and
  completed tournaments remain readable with a valid code; writes remain
  governed by their workflow state.
- Workspace responses omit a default invite code. Private bearer reads may
  echo only the exact validated code. Active members use code-free navigation.
  When no code was echoed, the organizer's Overview reads
  `GET /api/v1/tournaments/{slug}/invites` and shows the newest active code
  for copying, including after play begins. This display does not put the
  organizer's code in navigation links or workspace requests. Invite
  `max_uses`/`use_count`/`remaining_uses` fields are compatibility metadata,
  not bearer authorization or consumption state.
- If the tournament detail workspace returns `401` or `403` during server
  rendering, the page passes only the denial status to the invite gate.
  Hydration skips the duplicate workspace read. Changing the invite code
  or viewer identity triggers a fresh access check. An unknown slug returns `404`.
- Custom invite codes at tournament creation and invite-code status lookup use
  the same strict raw-code validator: exactly 10–24 ASCII alphanumeric
  characters, canonicalized to uppercase. Punctuation, Unicode, control,
  whitespace, duplicate bearer query values and wrong lengths are rejected
  with a generic `422` before persistence; the API error never echoes the raw
  credential. Auto-generated codes use this same invariant.
- Public participant and workspace payloads use the public roster DTO and do
  not expose moderation notes, moderator identity or moderation timestamps.
  Organizer-only participant management uses a separate management DTO that
  retains those fields.
- Platform admins manage registration participation through
  `/api/v1/admin/tournaments/{slug}/participants`: `GET` returns the paginated
  participant list with server-owned status choices and capabilities; `POST`
  admits by `user_id`; `PATCH /{participant_id}` changes the participant status
  and moderation note; `DELETE /{participant_id}` retains the record as
  `disqualified`. The exact `participant_id` list filter supports stable URL
  selection. Capability `blocked_reason_code` values identify terminal
  tournaments (`tournament_terminal`), global bans
  (`global_tournament_ban`), unavailable statuses (`no_available_status`),
  locked rosters (`locked_roster`), existing matches (`matches_exist`) and
  closed registration (`registration_closed`) while `blocked_reason` remains
  available to existing clients. These commands do not edit team slots or
  assignment JSON; the separate roster controls own those changes.
- Participant statuses are `registered`, `confirmed`, `checked_in`,
  `withdrawn` and `disqualified`. A participant removal keeps the row and its
  moderation history. Inactive rows can be restored only through the explicit
  status command while the tournament workflow allows it, before a roster is
  locked or match rows exist, and while the account is not globally banned.
- `GET /api/v1/admin/users/{user_id}/tournament-ban` returns the current state
  and an impact preview. `POST` applies the ban and `DELETE` clears it; both
  require a reason, the exact `preview_token`, and `confirmed: true`. A stale
  impact returns `409` and requires a new preview and operator review. The
  preview separates rows to disqualify from active rows that must remain in a
  locked roster or a tournament with matches. It reports stable tournament
  references and the allowed resolution for every retained row.
- A ban retains participant rows in tournament history. It disqualifies active
  rows only in nonterminal tournaments with no locked assignment and no match,
  releasing their participant slots and active commitments and pruning their
  active Ready Check or captain participation. Completed or cancelled
  tournaments, locked rosters and match history are not rewritten; the ban
  response reports any continuing active rows. The reason is not included in
  public participant or workspace responses.
- Clearing a ban only restores eligibility for future admission and permitted
  status changes. It never restores rows disqualified by the ban. An active
  row retained in a locked roster or tournament with matches remains in that
  history, while its Ready Check, captain and automatic assignment actions
  remain unavailable during the ban.
- Ready-check, captain selection, assignment, roster lock and bracket changes
  are server-owned transitions. The UI never infers permission or state.
- Closing a regular Ready Check fixes the Deadlock rank and subrank,
  playtime, roles, hero pool, captain preference and profile dream slots for
  that round. Each tournament uses its own source round. Later profile
  edits affect future rounds. Selection still requires a recorded yes vote,
  active participation, eligibility and availability on the tournament dates.
- After teams form, `GET /api/v1/tournaments/{slug}/profiles/{user_id}` shows
  a roster member's card to authorized participants, the organizer and
  platform admins. A recorded yes and a snapshot in the roster's source
  round give `gameplay_frozen: true`. Otherwise the card shows the current
  profile, including for legacy rounds and manual fixtures. The nickname,
  avatars, banner and permitted contacts (Discord, Telegram and Steam) stay
  current in both cases. The card excludes email and dream slots. Invite
  codes alone never authorize a card.
- The Teams tab opens the selected roster from the workspace or requests
  `GET /api/v1/tournaments/{slug}/bracket?teams_view=full&team_id={team_id}`
  under the same bracket read permissions. The selected response omits
  matches. For viewers authorized to see tournament player cards, this
  selected-team read also supplies roles and heroes for starters and
  reserves using the same snapshot and fallback rules as the cards.
  Summary reads stay compact. The player panel uses the profile editor's card with the
  authorized tournament data and visible Discord and Telegram handles.
- Admin and superadmin users can resume manual tournament test fixtures through
  `/api/v1/admin/tournament-tests`. A fixture starts with open registration;
  public fixtures are visibly prefixed `[TEST]`. The admin-only response
  carries the invite code for either visibility without adding it to the
  ordinary public tournament DTO.
- A manual fixture opts out of scheduled Deadlock automation. Admins explicitly
  start and close Ready Check, then may add up to 50 fixture-owned synthetic
  players with complete profiles and confirmed registrations. Synthetic
  readiness is stored as fixture preparation; it never inserts a vote into a
  closed Ready Check. The ordinary Ready Check vote and no-show rules remain
  unchanged for other tournaments.
- Manual fixture generation uses the normal captain, assignment, roster-lock
  and bracket handoff. In this test-only path every active human registrant is
  a required assignment member even when their real Ready Check vote is not
  `yes`; the vote record is never changed. Generation is blocked until every
  active human has a Deadlock profile. Team sizing uses complete seven
  player teams and selects the largest supported size that fits all humans and
  prepared fakes. The API reports exact filler needs and blocks sessions that
  exceed the 50-fake capacity. The transaction verifies persisted team members
  and active commitments include every human before commit.
- Manual fixture deletion requires the exact tournament name, verifies durable
  fixture ownership, locks synthetic user rows and rejects users referenced
  outside that fixture. It removes the fixture tournament and only its owned
  synthetic accounts; humans are retained. The normal media cleanup guard also
  applies. The general admin tournament-delete route refuses marked fixtures.
  Before rolling application code back to a version that does not honor the
  fixture marker, clean up active test fixtures with this admin API. The
  migration is additive; production rollback does not run Alembic downgrade.
  A direct downgrade discards ban state and audit actor provenance when those
  fields contain data; see the [ban ADR](adr/tournament-participation-ban.md).
- The hidden legacy captain `respond`, `close` and `finalize` routes remain
  compatibility writers only; each takes the tournament workflow lock and
  revalidates the round/participant state before committing. Automation and
  the visible flow remain authoritative for new captain selection.
- At first lock the server rechecks all eligible yes voters, including
  surplus players. It can replace unavailable players and reselect captains
  automatically. Each team has one captain, five other starters and its own
  reserve. Captains cannot choose players. There is no shared reserve pool.
  Only the six starters count toward team strength and seeding.
- If the planned teams no longer fit, the server tries the largest smaller
  supported power of two that fits. For example, 27 available players can
  form two teams of seven. Fewer than 14 block the lock. The server never
  starts a partial team or gives a bye.
- Locking a published assignment commits all seven members per team, marks
  the run locked, seeds the full bracket and advances the revision once in
  one transaction. See the [roster lock order](production-architecture.md#invariants).
  Automation never reforms locked teams, even when players become available
  later. Repeating the organizer lock can recover a legacy locked roster
  with revision `0` and no matches. An existing graph is never reseeded or
  renumbered.
- The [admin roster commands](adr/admin-roster-control-center.md) allow
  pre-match corrections. A locked or bracketed roster requires an explicit
  superadmin override and reason. A replacement in a regular frozen round
  needs a yes vote and gameplay from that source round. Legacy and fixture
  corrections retain live inputs. Corrections respect overlapping commitments
  and preserve team keys, bracket topology and assignment history.
- The manager/admin `matches/seed-opening-round` endpoint remains a guarded
  compatibility/recovery surface for already-locked legacy rosters. A normal
  lock response is already followed by a full bracket; calling the endpoint
  afterward is a duplicate-seed conflict.
- Confirming a single-elimination loss releases the losing team immediately,
  including its reserve. Completion or cancellation releases all remaining
  commitments. Withdrawal or disqualification releases the affected player's
  commitment. Reopening an eligible non-final result or a tournament must
  reacquire every required commitment atomically. An overlapping roster
  blocks that correction with `409`. Release leaves roster history intact.
- A signed-in active participant's workspace includes their bracket team key
  in `tournament.current_user_team_id` and their reserve status in
  `tournament.current_user_is_substitute`, even after elimination. These fields
  come from that tournament's roster. Other viewers receive null and false.
  Invite links grant no team membership or additional profile access.
- At creation, `match_format`, `semifinal_format` and `final_format` independently
  select BO1, BO3 or BO5 for rounds before the semifinals, the semifinals
  and the final. An omitted semifinal format inherits `match_format`.
  The bracket determines the stages from its actual depth after roster lock.
  When an organizer stages rounds manually, exactly two matches in the latest
  round use the semifinal format even before the final is created.
- Only the tournament owner and platform admins can change the schedule and
  score on the bracket board. The standalone match page is read-only. Completed
  and cancelled tournaments disable both actions. The board sends the current
  revision with every edit. A conflicting change requires a fresh read.
- Round scheduling sets the default for all matches in one round, including
  pairs awaiting qualification. Organizers can keep or replace individual
  times and explicitly cleared slots. A match can return to the round time.
  The board displays Moscow time. A new start must be in the future, at or
  after its source matches and at or before its dependent match.
- Series scoring requires both teams and closed registration or a tournament
  in progress. A nonzero score below the winning threshold leaves the series
  live, including a tie. A 0–0 reset returns it to scheduled. One team reaching
  the required wins completes the match and advances the winner. Changing
  or clearing a winner requires reacquiring the eliminated team's commitments.
  Once a later round exists, the match must also have a linked, unplayed
  destination. A manually staged round without that link blocks the change
  with `409`, even before play begins. A score correction that preserves
  the winner leaves later matches unchanged.
- Match scheduling and result changes use tournament locks and revision checks.
  The bracket page requests `workspace_view=bracket_board` with
  `participants_limit=0` and `include_current_user=false`. It receives the
  complete match graph, team summaries, revision and viewer capabilities in one
  response. Team member lists are empty and Ready Check and auto-assignment
  state are null. The default `bracket` view retains full rosters and authorized
  workflow state. Each view has its own workspace ETag. Explicit mutations may
  refetch their authoritative result. Passive changes appear on manual reload.
- `POST /api/v1/tournaments/{slug}/matches/{match_id}/report` returns the
  scored match by default. The board sends `series_score=true` to allow live
  scores and corrections. Other callers must submit a winning result.
  The organizer board requests `?return_bracket=summary`
  to receive the updated match graph, team summaries and manager capabilities
  at the new revision. Reporting the final completes the tournament and
  disables further match changes. If the summary is missing or invalid, or the
  server returns a revision conflict, the board [refreshes the bracket](production-architecture.md#request-and-data-flow)
  without resubmitting the score.
- Public and personal tournament cards are served from the rebuildable
  `tournament_list_read_models` projection with indexed filters and cursor/keyset
  pagination. Invalid ranks or cursors on the public list return `422` even
  when the [page is cached](production-architecture.md#request-and-data-flow).
  Source tables remain authoritative. `/tournaments/mine` is private and uncached.

Workflow changes require the dedicated workflow guardrails and role-matrix
regression coverage.

The participation-ban lock order, preview fingerprint and additive schema are
recorded in the [tournament participation ban ADR](adr/tournament-participation-ban.md).

## Public content

The API fetches official Steam news for Deadlock app `1422450`, sanitizes it to
bounded structured text and never renders source HTML. Patch detail order is:
general, Urn, Unstable Rift, item categories/cost, then heroes. Hero, item,
ability, rank and objective assets are accepted only from their explicit source
allowlists; invalid or unavailable data retains the last safe cache/fallback.
Patch hero headings and hero reference labels use canonical English names from
the patch section/entity identity; translated hero display names are not shown
as headings or repeated captions. Catalog ability descriptions are rendered
only as part of a semantically marked new-hero introduction overview. Ordinary
patch ability references retain their icon and name without catalog ability
description text. Source patch prose remains intact, and item/hero reference
metadata keeps its existing display behavior.

The home page shows up to four patches and four videos in the server-rendered
page. Its main links stay usable while a pending feed streams or if the feed
fails. The browser makes no separate feed request. The featured patch carries
the NEW ribbon for its first 72 hours, evaluated when the server renders it.
Home summaries use a bounded Redis fresh/stale
cache. Patch details and asset catalogs have versioned keys. YouTube
discovery returns at most four regular channel videos and validates
thumbnail hosts.

## Support delivery

`POST /api/v1/content/support/messages` validates a reply address, category and
10–1000-character message, applies Redis rate limiting and a honeypot, and sends
directly through the configured mail provider. Message content is not stored in
PostgreSQL, Redis, audit payloads or application logs. Redis holds only a
short-lived hashed-client counter.

`GET /api/v1/content/support/status` disables the form when delivery is not
configured. The browser never receives the configured recipient address.
