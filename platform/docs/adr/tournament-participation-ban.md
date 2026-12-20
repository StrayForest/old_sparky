# Tournament participation ban

- Status: Accepted
- Owner: Platform API, domain and persistence maintainers
- Date: 2026-12-20
- Last reviewed: 2026-12-20

## Decision

Platform admins and superadmins can manage a tournament's participant records
and can set or clear a global participation-only ban on a user. The ban does
not deactivate or suspend the account. Its reason is private to admin
responses. Admissions, restoration to an active participant status, Ready
Check votes, captain responses and automatic roster candidate selection all
check the ban in PostgreSQL. Inactive participant restoration is also
unavailable after a roster is locked or match rows exist.

Admin participant commands use a separate `/admin/tournaments/{slug}/participants`
surface. Participant add uses the stable user ID, status moderation returns the
updated participant, and removal changes status to `disqualified` while
retaining the record and moderation audit. Participant capabilities and valid
status choices come from the server. Team and slot roster commands remain on
the existing admin roster surface.

The user ban surface has a GET impact preview, POST ban and DELETE clear
operation at `/admin/users/{user_id}/tournament-ban`. A mutation requires a
reason, the exact preview token and `confirmed: true`. The fingerprint covers
the active nonterminal participant IDs and statuses, tournament lifecycle,
match presence, locked assignment presence and stable tournament labels. A
changed scope returns `409`; the operator must fetch and review a new preview.
The client does not retry the operation automatically.
Capability DTOs preserve the explanatory `blocked_reason` string and expose a
stable `blocked_reason_code` for operator-facing copy. Ban mutation errors use
stable codes for stale previews, missing confirmation, duplicate bans, clearing
an inactive ban and invalid reasons.

A ban keeps all participant rows. In nonterminal tournaments with no locked
assignment and no matches, currently active rows become `disqualified`, their
participant slots and active commitments are released, and active Ready Check
or captain eligibility is pruned. Completed and cancelled tournaments are
untouched. Active rows in locked rosters or tournaments with matches remain
unchanged and are returned as explicit remaining impact with a resolution
reference. No match result, bracket, team or assignment snapshot is rewritten
or rebalanced. Clearing the ban never restores previously disqualified rows.

## Locking and race handling

Ban mutation snapshots the current impact, locks only the referenced tournament
rows in ascending ID order, then locks the target user row and recomputes the
fingerprint. It writes the ban and applies the planned participant changes in
the same transaction. Any drift aborts with `409` and rolls back the full
mutation. Clearing the ban uses the same preview lock protocol and only clears
the user state.

All admission and restoration writers hold the tournament row before the user
row. If a join wins the user lock, its participant row commits before the ban
rechecks the preview, so the ban receives a stale-preview conflict. If the ban
wins, a waiting join fails the final user-row check. New admission, organizer
admission, admin admission and inactive restoration share this gate. The user
row remains the final eligibility authority; Redis is not involved.

## Persistence and audit

Migration `20261220_0057` adds nullable `users.tournament_ban_reason`,
`users.tournament_banned_at` and `users.tournament_banned_by_user_id`. Reason
and timestamp nullability must match; deleting the moderator sets only the
actor reference to NULL. `audit_logs.actor_kind` is nullable and accepts
`user`, `system` or `deleted_user`. Historical rows stay NULL because their
original author cannot be reconstructed; the API renders that state as
`unknown`. New events through the shared audit helper explicitly identify
user or system authors, and user deletion marks existing actor events as
`deleted_user` before its foreign key is cleared.

The schema downgrade removes the additive ban and actor-provenance columns so
the populated migration scenario can exercise a real upgrade/downgrade edge.
If those columns contain data, Alembic emits a warning because a direct
downgrade discards the ban state and actor provenance. Do not run that
downgrade against production data. Production application rollback switches
code only and keeps the additive schema, as required by the
[production rollback runbook](../production-rollback-runbook.md).

## Consequences

- Admins can inspect the precise effect before confirming a ban, including
  active participation that remains in immutable roster or match history.
- Tournament history is stable, while all future eligibility decisions see the
  ban from PostgreSQL under the established Tournament-to-User lock order.
- The participant rows disqualified by a ban require a later explicit admin
  status change after unban; they are never restored implicitly.
