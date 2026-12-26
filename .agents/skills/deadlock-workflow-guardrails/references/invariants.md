# Deadlock Workflow Invariants

- Only the profile owns editable dream slots. Replace-all writes lock the
  user/profile and leave one complete payload within the supported range.
  Never add a separate tournament dream-slot API, model or table.
- Ready-check, captain round, assignment run, roster publish, and roster lock state stay scoped to eligible participants and organizers.
- Lifecycle writers lock the tournament first, revalidate state and follow
  the [secondary lock order](../../../../platform/docs/production-architecture.md#invariants).
  Ordinary active-round votes follow the [vote guards](../../../../platform/docs/adr/ready-check-and-bracket-boundary.md).
  Redis only coalesces work.
- The database prevents ambiguous cardinal workflow rows: one active
  ready-check and one canonical captain/assignment/published-or-locked roster
  state as defined by the model. Application checks are not the final guard.
- A ready vote may persist only for an active round and eligible active
  participant; closing or excluding cannot race a late vote into persistence.
- Withdrawn or disqualified participants are excluded from ready-check eligibility and downstream captain/assignment inputs.
- Freeze gameplay and profile dream slots once on every regular Ready Check
  close. Capture eligible players even if a vote is still committing. Use
  only the source round's recorded yes votes for frozen cards and selection.
  Keep contact and identity fields live and enforce card access separately.
- Apply the [tournament contract](../../../../platform/docs/product-reference.md#tournament-contract).
  An overlapping commitment warns the player without blocking registration
  or a vote. Only roster lock reserves dates. PostgreSQL excludes overlapping
  active periods per user, including both Moscow calendar endpoints.
- At first lock, lock active unbanned snapshot users in ID order, then
  recheck yes votes, eligibility and overlaps. Use all available yes voters,
  including surplus, before reducing to a smaller supported power of two.
  Require at least two complete teams of seven with one distinct reserve
  per team. Never use byes, a common reserve pool or captain picks. Never
  shrink a manual fixture or automatically reform a locked roster. Keep
  pre-match corrections behind [admin roster permissions](../../../../platform/docs/adr/admin-roster-control-center.md)
  and validate replacements against the source round and dates.
- Release the entire losing team on confirmed elimination. Release remaining
  commitments on the final or cancellation and affected commitments on
  withdrawal or disqualification. Reopening requires atomic reacquisition
  without date conflicts. Preserve the historical roster on release.
- The periodic reconciliation job may repair terminal, eliminated, or roster-mismatched commitments, but normal write paths remain responsible for synchronous release.
- Auto-assignment remains bounded and deterministic.
- Starter balance is based on captain plus five starters; reserve does not affect spread, MAD, STD, or seeding.
- Slot roles are hard constraints; hero preferences are soft quality signals.
- Locked roster is the handoff into match creation and bracket progression.
- Terminal tournament states freeze organizer match administration.
