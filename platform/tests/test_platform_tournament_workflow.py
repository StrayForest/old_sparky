from __future__ import annotations

from datetime import UTC, datetime, timedelta
import unittest

from sqlalchemy import delete, func, select, update

from apps.platform_api.app.services import deadlock_automation, tournament_workflow
from apps.platform_api.app.services.deadlock_ready_profiles import (
    freeze_ready_profiles,
    load_ready_profile_snapshot,
    load_ready_user_profile,
    ready_profile_read_scope,
)
from python_packages.platform_domain.deadlock import AutoAssignmentEngine
from python_packages.platform_domain.tournaments import (
    ExistingBracketMatchState,
    TournamentWorkflowError,
    available_match_statuses,
    available_tournament_statuses,
    build_next_round_matches,
    build_seeded_opening_round_matches,
    can_view_tournament_summary,
    can_view_tournament_workspace,
    can_organizer_manage_participants,
    can_organizer_moderate_participants,
    can_self_join_tournament,
    can_self_leave_tournament,
    ensure_deadlock_match_staging_allowed,
    eliminated_team_id_for_single_elimination,
    ensure_completed_match_reopen_allowed,
    ensure_match_admin_actions_allowed,
    ensure_match_deletion_allowed,
    ensure_match_report_allowed,
    ensure_match_round_staging_allowed,
    ensure_match_schedule_allowed,
    ensure_tournament_completion_has_final_result,
    ensure_deadlock_registration_changes_allowed,
    ensure_deadlock_roster_staging_allowed,
    ensure_match_team_ids_are_locked,
    ensure_participant_restoration_allowed,
    ensure_invite_claimable,
    invite_is_active,
    next_match_statuses,
    next_participant_statuses,
    next_tournament_statuses,
    resolve_match_report,
    match_format_for_round,
    transition_participant_status,
    transition_match_status,
    transition_tournament_status,
)
from python_packages.platform_infra.db import session_factory
from python_packages.platform_infra.models import (
    DeadlockDreamSlot,
    DeadlockProfile,
    PlayerProfile,
    PlayerTournamentCommitment,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainEntry,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentDeadlockReadyVote,
    TournamentMatch,
    TournamentParticipant,
    TournamentTeamMember,
    User,
    new_uuid,
)
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


class PlatformReadyProfileTests(PlatformIsolatedAsyncioTestCase):
    async def test_close_freezes_gameplay_and_shortage_rebuilds_complete_smaller_bracket(self):
        now = datetime.now(UTC)
        users = [new_uuid() for _ in range(32)]
        captain = users[0]
        declined, outside_rank, suspended, banned = users[28:]
        async with session_factory()() as db:
            db.add_all(
                User(id=uid, email=f"{uid}@example.com", display_name=f"Player {index}")
                for index, uid in enumerate(users)
            )
            await db.flush()
            tournament = Tournament(
                slug=f"ready-{new_uuid()}", name="Snapshot", format_slug="solo",
                teams_count=4, organizer_user_id=captain, status="registration_closed",
                allowed_ranks=["Eternus", " Phantom ", "Eternus"],
            )
            db.add(tournament)
            await db.flush()
            ready = TournamentDeadlockReadyRound(
                tournament_id=tournament.id, status="active", eligible_user_ids=users,
            )
            db.add(ready)
            await db.flush()
            for index, uid in enumerate(users):
                db.add_all([
                    TournamentParticipant(tournament_id=tournament.id, user_id=uid, status="checked_in"),
                    DeadlockProfile(
                        user_id=uid, rank="Eternus" if index == 0 else "Phantom", subrank=6,
                        playtime="1501-2000", roles=["Carry", "Semi-Carry", "Support", "Semi-Support"],
                        pool=["Abrams", "Kelvin"], captain_priority="yes" if index < 4 else "no",
                    ),
                ])
                if uid != captain:
                    db.add(TournamentDeadlockReadyVote(
                        round_id=ready.id, user_id=uid, choice="no" if uid == declined else "yes",
                        responded_at=now,
                    ))
            db.add(DeadlockDreamSlot(
                user_id=captain, slot_number=1, allowed_roles=["Carry"], desired_heroes=["Abrams"],
            ))
            await db.flush()
            # The players joined with an eligible rank and active account.
            # Their eligibility changed before the round closed.
            await db.execute(update(DeadlockProfile).where(
                DeadlockProfile.user_id == outside_rank
            ).values(rank="Oracle"))
            await db.execute(update(User).where(User.id == suspended).values(status="suspended"))
            await db.execute(update(User).where(User.id == banned).values(
                tournament_banned_at=now, tournament_ban_reason="Fixture ban",
            ))
            with ready_profile_read_scope(db):
                self.assertTrue(await deadlock_automation._ensure_ready_check_closed(
                    db, tournament=tournament, now=now
                ))
                cached = await load_ready_profile_snapshot(db, tournament_id=tournament.id, round_id=ready.id)
            self.assertEqual(set(cached), set(users) - {outside_rank, suspended, banned})
            self.assertNotIn("username", cached[captain])
            self.assertEqual(cached[users[5]]["captain_priority"], "no")
            for uid in (captain, declined, outside_rank, suspended, banned):
                self.assertIsNone(await load_ready_user_profile(db, tournament_id=tournament.id, user_id=uid))
            await db.execute(update(DeadlockProfile).where(
                DeadlockProfile.user_id == outside_rank
            ).values(rank="Phantom"))
            await db.execute(update(User).where(User.id.in_((suspended, banned))).values(
                status="active", tournament_banned_at=None, tournament_ban_reason=None,
            ))
            await db.execute(update(DeadlockProfile).where(DeadlockProfile.user_id == captain).values(
                rank="Oracle", subrank=1, playtime="501-1000", roles=["Support"], pool=["Seven"],
                captain_priority="no",
            ))
            await db.execute(update(DeadlockDreamSlot).where(DeadlockDreamSlot.user_id == captain).values(
                allowed_roles=["Support"], desired_heroes=["Seven"],
            ))
            db.add(PlayerProfile(user_id=captain, display_name="New nickname"))
            # A request admitted before close may finish writing afterwards.
            # Its late YES must use the profile at close, never the edited one.
            db.add(TournamentDeadlockReadyVote(
                round_id=ready.id, user_id=captain, choice="yes", responded_at=now - timedelta(seconds=1)
            ))
            await freeze_ready_profiles(db, tournament=tournament, ready_round=ready)
            self.assertEqual(
                await load_ready_profile_snapshot(db, tournament_id=tournament.id, round_id=ready.id),
                cached,
            )
            self.assertTrue(await deadlock_automation._ensure_captain_round_started(
                db, tournament=tournament, now=now
            ))
            round_row = await db.scalar(select(TournamentDeadlockCaptainRound).where(
                TournamentDeadlockCaptainRound.tournament_id == tournament.id
            ))
            inputs = await tournament_workflow.build_deadlock_auto_assignment_inputs(
                db, tournament_id=tournament.id, captain_round=round_row
            )
            self.assertEqual(
                {row["user_id"] for row in (*inputs.captain_rows, *inputs.ready_player_rows)},
                set(users[:28]),
            )
            team_lead = next(row for row in inputs.captain_rows if row["user_id"] == captain)
            self.assertEqual(team_lead["username"], "New nickname")
            for key in ("rank", "subrank", "playtime", "roles", "pool"):
                self.assertEqual(team_lead[key], cached[captain][key])
            self.assertEqual(inputs.dream_slot_rows, ({
                "team_id": team_lead["team_id"], "slot_number": 1,
                "allowed_roles": ["Carry"], "desired_heroes": ["Abrams"],
            },))
            with self.subTest("ordered captain projection, repair and identity refresh"):
                probe = await db.begin_nested()
                try:
                    await self._check_captain_entries(db, round_row, declined, now)
                finally:
                    await probe.rollback()
                    await db.refresh(round_row)
            generated = AutoAssignmentEngine().solve(
                inputs.captain_rows, inputs.ready_player_rows, inputs.dream_slot_rows
            )
            published = TournamentDeadlockAssignmentRun(
                tournament_id=tournament.id, source_captain_round_id=round_row.id,
                source_ready_round_id=ready.id, status="published", summary_text=generated.summary_text,
                published_at=now, result_snapshot={
                    **generated.result_snapshot, "input_fingerprint": inputs.input_fingerprint
                },
            )
            db.add(published)
            # A newer round cannot change the gameplay shown on an existing roster.
            db.add(TournamentDeadlockReadyRound(
                tournament_id=tournament.id, status="closed", profile_snapshot={},
            ))
            self.assertEqual(
                await load_ready_user_profile(db, tournament_id=tournament.id, user_id=captain),
                cached[captain],
            )
            # Withdrawal, account suspension and a ban after publication must
            # all be observed before the final two full teams are activated.
            await db.execute(update(TournamentParticipant).where(
                TournamentParticipant.tournament_id == tournament.id,
                TournamentParticipant.user_id == users[1],
            ).values(status="withdrawn"))
            await db.execute(update(User).where(User.id == users[2]).values(status="suspended"))
            await db.execute(update(User).where(User.id == users[3]).values(
                tournament_banned_at=now, tournament_ban_reason="Late fixture ban",
            ))
            result = await tournament_workflow.finalize_deadlock_assignment_with_commitments(
                db, tournament=tournament, run_row=published, actor_user_id=captain, now=now
            )
            self.assertEqual(result, (True, tuple(sorted(users[1:4]))))
            self.assertEqual((round_row.teams_count, published.status, tournament.bracket_revision), (2, "locked", 1))
            members = list(await db.scalars(select(TournamentTeamMember).where(
                TournamentTeamMember.tournament_id == tournament.id
            )))
            self.assertEqual(len(members), 14)
            self.assertEqual(sum(member.roster_role == "substitute" for member in members), 2)
            self.assertEqual(next(member.rank for member in members if member.user_id == captain), "Eternus")
            self.assertTrue({member.user_id for member in members}.issubset({captain, *users[4:28]}))
            self.assertEqual(await db.scalar(select(func.count()).select_from(PlayerTournamentCommitment).where(
                PlayerTournamentCommitment.tournament_id == tournament.id
            )), 14)
            self.assertEqual(await db.scalar(select(func.count()).select_from(TournamentMatch).where(
                TournamentMatch.tournament_id == tournament.id
            )), 1)
            # A missing graph on an advanced or terminal tournament is not
            # the repairable pre-handoff state. Never recreate these rows.
            await db.execute(delete(TournamentMatch).where(TournamentMatch.tournament_id == tournament.id))
            await db.execute(delete(PlayerTournamentCommitment).where(
                PlayerTournamentCommitment.tournament_id == tournament.id
            ))
            for status, revision in (("registration_closed", 1), ("completed", 0), ("cancelled", 0)):
                tournament.status = status
                tournament.bracket_revision = revision
                with self.assertRaises(TournamentWorkflowError):
                    await tournament_workflow.finalize_locked_deadlock_assignment_with_commitments(
                        db, tournament=tournament, run_row=published, actor_user_id=captain, now=now
                    )
                self.assertIsNone(await db.scalar(select(PlayerTournamentCommitment.id).where(
                    PlayerTournamentCommitment.tournament_id == tournament.id
                )))
                self.assertIsNone(await db.scalar(select(TournamentMatch.id).where(
                    TournamentMatch.tournament_id == tournament.id
                )))
            await db.rollback()

    async def _check_captain_entries(self, db, captain_round, declined, now):
        entry = TournamentDeadlockCaptainEntry
        scope = entry.round_id == captain_round.id
        candidates = await tournament_workflow._regular_assignment_players(
            db, captain_round.tournament_id, captain_round.source_ready_round_id,
        )

        async def read():
            return (await db.execute(select(
                entry.user_id, entry.offer_order, entry.state, entry.assigned_team_id, entry.responded_at,
            ).where(scope).order_by(entry.offer_order))).all()

        async def assigned():
            return await tournament_workflow._assigned_captain_teams(db, captain_round=captain_round)

        async def reconcile():
            return await tournament_workflow._reconcile_captain_entries(
                db, captain_round=captain_round, candidate_rows=candidates, now=now,
            )

        original = await read()
        self.assertEqual(len(original), 28)
        captains = {r.user_id: r.assigned_team_id for r in original if r.state == "assigned"}
        self.assertEqual(len(captains), 4)
        self.assertEqual(await assigned(), captains)
        first, last = original[0], original[-1]
        queued = scope & (entry.user_id == last.user_id)

        # Older rounds may have only ordered offers, an assigned state
        # without a team, or a team number without the assigned state.
        await db.execute(update(entry).where(scope).values(
            state="queued", assigned_team_id=None, responded_at=None,
        ))
        self.assertEqual(await assigned(), {r.user_id: str(r.offer_order) for r in original[:4]})
        await db.execute(update(entry).where(scope, entry.user_id == first.user_id).values(state="assigned"))
        await db.execute(update(entry).where(queued).values(assigned_team_id="9"))
        self.assertEqual(await assigned(), {first.user_id: str(first.offer_order), last.user_id: "9"})
        self.assertEqual(await reconcile(), ((), captains))
        self.assertEqual(await read(), original)

        for change in (
            {"offer_order": 99}, {"assigned_team_id": "extra"}, {"state": "declined"},
            {"responded_at": now - timedelta(seconds=1)},
        ):
            with self.subTest(change=next(iter(change))):
                await db.execute(update(entry).where(queued).values(**change))
                self.assertEqual(await reconcile(), ((), captains))
                self.assertEqual(await read(), original)

        # Equal cardinality with one unavailable user must still cancel that
        # user and replace the missing candidate.
        await db.execute(update(entry).where(queued).values(user_id=declined))
        self.assertEqual(await reconcile(), ((declined,), captains))
        extra = scope & (entry.user_id == declined)
        self.assertEqual((await db.execute(select(
            entry.state, entry.assigned_team_id, entry.responded_at,
        ).where(extra))).one(), ("cancelled", None, now))
        await db.execute(delete(entry).where(extra))
        self.assertEqual(await read(), original)
        await db.execute(delete(entry).where(queued))
        self.assertEqual(await reconcile(), ((), captains))
        self.assertEqual(await read(), original)

        # Leave an obsolete identity in this session while PostgreSQL already
        # has the canonical row. A scalar-only check would leave it stale.
        await db.execute(update(entry).where(queued).values(state="offered"))
        stale = await db.scalar(select(entry).where(queued))
        await db.execute(update(entry).where(queued).values(state="queued").execution_options(
            synchronize_session=False,
        ))
        self.assertEqual(stale.state, "offered")
        self.assertEqual(await reconcile(), ((), captains))
        self.assertEqual(stale.state, "queued")
        with db.no_autoflush:
            stale.assigned_team_id = "local"
            self.assertEqual((await assigned())[last.user_id], "local")
        await db.refresh(stale)
        db.expunge(stale)
        await db.execute(delete(entry).where(queued))
        pending = entry(round_id=captain_round.id, user_id=last.user_id, offer_order=99)
        db.add(pending)
        self.assertEqual(await reconcile(), ((), captains))
        self.assertEqual(pending.offer_order, last.offer_order)
        self.assertEqual(await read(), original)


class PlatformTournamentWorkflowTests(unittest.TestCase):
    def test_single_elimination_returns_only_the_losing_team(self):
        self.assertEqual(
            eliminated_team_id_for_single_elimination(
                home_team_id="home",
                away_team_id="away",
                winner_team_id="home",
            ),
            "away",
        )
        with self.assertRaises(TournamentWorkflowError):
            eliminated_team_id_for_single_elimination(
                home_team_id="home",
                away_team_id="home",
                winner_team_id="home",
            )

    def test_tournament_status_flow_exposes_next_steps(self):
        self.assertEqual(
            next_tournament_statuses("registration_closed"),
            ("registration_open", "in_progress", "cancelled"),
        )
        self.assertEqual(
            transition_tournament_status("registration_closed", "in_progress"),
            "in_progress",
        )

    def test_deadlock_handoff_requires_locked_roster_before_in_progress(self):
        self.assertEqual(
            available_tournament_statuses(
                "registration_closed",
                format_slug="solo",
                has_locked_deadlock_roster=False,
            ),
            ("registration_open", "cancelled"),
        )
        with self.assertRaises(TournamentWorkflowError):
            transition_tournament_status(
                "registration_closed",
                "in_progress",
                format_slug="solo",
                has_locked_deadlock_roster=False,
            )

    def test_deadlock_locked_roster_blocks_reopening_registration(self):
        self.assertEqual(
            available_tournament_statuses(
                "registration_closed",
                format_slug="solo",
                has_locked_deadlock_roster=True,
            ),
            ("in_progress", "cancelled"),
        )
        with self.assertRaises(TournamentWorkflowError):
            transition_tournament_status(
                "registration_closed",
                "registration_open",
                format_slug="solo",
                has_locked_deadlock_roster=True,
            )

    def test_tournament_status_flow_rejects_invalid_jump(self):
        with self.assertRaises(TournamentWorkflowError):
            transition_tournament_status("registration_open", "completed")

    def test_join_and_leave_rules_follow_registration_window(self):
        self.assertTrue(can_self_join_tournament("registration_open"))
        self.assertFalse(can_self_join_tournament("registration_closed"))
        self.assertTrue(can_self_leave_tournament("registration_closed"))
        self.assertFalse(can_self_leave_tournament("in_progress"))

    def test_tournament_summary_visibility_requires_auth_for_invite_only(self):
        self.assertTrue(
            can_view_tournament_summary(
                tournament_visibility="public",
                has_authenticated_user=False,
            )
        )
        self.assertFalse(
            can_view_tournament_summary(
                tournament_visibility="invite_only",
                has_authenticated_user=False,
            )
        )
        self.assertTrue(
            can_view_tournament_summary(
                tournament_visibility="invite_only",
                has_authenticated_user=True,
            )
        )

    def test_tournament_workspace_visibility_stays_scoped_for_invite_only(self):
        self.assertTrue(
            can_view_tournament_workspace(
                tournament_visibility="public",
                is_participant=False,
                is_organizer=False,
                is_admin=False,
            )
        )
        self.assertFalse(
            can_view_tournament_workspace(
                tournament_visibility="invite_only",
                is_participant=False,
                is_organizer=False,
                is_admin=False,
            )
        )
        self.assertTrue(
            can_view_tournament_workspace(
                tournament_visibility="invite_only",
                is_participant=True,
                is_organizer=False,
                is_admin=False,
            )
        )
        self.assertTrue(
            can_view_tournament_workspace(
                tournament_visibility="invite_only",
                is_participant=False,
                is_organizer=True,
                is_admin=False,
            )
        )
        self.assertTrue(
            can_view_tournament_workspace(
                tournament_visibility="invite_only",
                is_participant=False,
                is_organizer=False,
                is_admin=True,
            )
        )

    def test_organizer_can_manage_participants_only_before_start(self):
        self.assertTrue(can_organizer_manage_participants("registration_open"))
        self.assertTrue(can_organizer_manage_participants("registration_closed"))
        self.assertFalse(can_organizer_manage_participants("in_progress"))

    def test_deadlock_registration_changes_block_after_locked_roster(self):
        with self.assertRaises(TournamentWorkflowError):
            ensure_deadlock_registration_changes_allowed(
                format_slug="solo",
                has_locked_deadlock_roster=True,
            )

    def test_organizer_can_moderate_participants_until_tournament_ends(self):
        self.assertTrue(can_organizer_moderate_participants("registration_closed"))
        self.assertTrue(can_organizer_moderate_participants("in_progress"))
        self.assertFalse(can_organizer_moderate_participants("completed"))

    def test_deadlock_staging_requires_closed_registration_and_unlocked_roster(self):
        with self.assertRaises(TournamentWorkflowError):
            ensure_deadlock_roster_staging_allowed(
                format_slug="solo",
                tournament_status="registration_open",
                has_locked_deadlock_roster=False,
                action_name="Deadlock ready-check",
            )

        with self.assertRaises(TournamentWorkflowError):
            ensure_deadlock_roster_staging_allowed(
                format_slug="solo",
                tournament_status="registration_closed",
                has_locked_deadlock_roster=True,
                action_name="Deadlock ready-check",
            )

        ensure_deadlock_roster_staging_allowed(
            format_slug="solo",
            tournament_status="registration_closed",
            has_locked_deadlock_roster=False,
            action_name="Deadlock ready-check",
        )

    def test_deadlock_match_creation_requires_locked_roster_handoff(self):
        with self.assertRaises(TournamentWorkflowError):
            ensure_deadlock_match_staging_allowed(
                format_slug="solo",
                has_locked_deadlock_roster=False,
            )

        ensure_deadlock_match_staging_allowed(
            format_slug="solo",
            has_locked_deadlock_roster=True,
        )

    def test_manual_match_team_ids_must_be_distinct_canonical_locked_ids(self):
        locked_team_ids = {"1", "2"}
        self.assertEqual(
            ensure_match_team_ids_are_locked(
                home_team_id="1",
                away_team_id="2",
                locked_team_ids=locked_team_ids,
            ),
            ("1", "2"),
        )
        for home_team_id, away_team_id in (
            (None, "2"),
            ("1", None),
            ("1", "1"),
            ("1", "99"),
        ):
            with self.subTest(home_team_id=home_team_id, away_team_id=away_team_id):
                with self.assertRaises(TournamentWorkflowError):
                    ensure_match_team_ids_are_locked(
                        home_team_id=home_team_id,
                        away_team_id=away_team_id,
                        locked_team_ids=locked_team_ids,
                    )

    def test_participant_restoration_is_limited_to_pre_workflow_windows(self):
        for tournament_status in ("registration_open", "registration_closed"):
            with self.subTest(tournament_status=tournament_status):
                ensure_participant_restoration_allowed(
                    tournament_status=tournament_status,
                    has_locked_deadlock_roster=False,
                )

        for tournament_status, has_locked_roster in (
            ("in_progress", False),
            ("registration_closed", True),
        ):
            with self.subTest(
                tournament_status=tournament_status,
                has_locked_roster=has_locked_roster,
            ):
                with self.assertRaises(TournamentWorkflowError):
                    ensure_participant_restoration_allowed(
                        tournament_status=tournament_status,
                        has_locked_deadlock_roster=has_locked_roster,
                    )

        with self.assertRaisesRegex(TournamentWorkflowError, "after matches are created"):
            ensure_participant_restoration_allowed(
                tournament_status="registration_closed",
                has_locked_deadlock_roster=False,
                has_matches=True,
            )

    def test_opening_round_seeding_uses_deadlock_team_pairing(self):
        seeded_matches = build_seeded_opening_round_matches(
            ("Team 1", "Team 2", "Team 3", "Team 4")
        )

        self.assertEqual(
            [(match.home_label, match.away_label, match.title) for match in seeded_matches],
            [
                ("Team 1", "Team 4", "Semifinal 1"),
                ("Team 2", "Team 3", "Semifinal 2"),
            ],
        )

    def test_opening_round_seeding_supports_eight_team_bracket(self):
        seeded_matches = build_seeded_opening_round_matches(
            tuple(f"Team {index}" for index in range(1, 9))
        )

        self.assertEqual(
            [(match.home_label, match.away_label) for match in seeded_matches],
            [
                ("Team 1", "Team 8"),
                ("Team 4", "Team 5"),
                ("Team 3", "Team 6"),
                ("Team 2", "Team 7"),
            ],
        )

    def test_opening_round_seeding_rejects_non_power_of_two_team_count(self):
        with self.assertRaises(TournamentWorkflowError):
            build_seeded_opening_round_matches(("Team 1", "Team 2", "Team 3"))

    def test_next_round_progression_uses_completed_winners_in_order(self):
        next_round = build_next_round_matches(
            1,
            ("Team 1", "Team 4", "Team 2", "Team 3"),
        )

        self.assertEqual(
            [(match.round_number, match.sequence_number, match.home_label, match.away_label, match.title) for match in next_round],
            [
                (2, 1, "Team 1", "Team 4", "Semifinal 1"),
                (2, 2, "Team 2", "Team 3", "Semifinal 2"),
            ],
        )

    def test_next_round_progression_creates_grand_final_from_semifinal_winners(self):
        next_round = build_next_round_matches(
            2,
            ("Team 1", "Team 2"),
        )

        self.assertEqual(len(next_round), 1)
        self.assertEqual(next_round[0].round_number, 3)
        self.assertEqual(next_round[0].title, "Grand Final")
        self.assertEqual((next_round[0].home_label, next_round[0].away_label), ("Team 1", "Team 2"))

    def test_next_round_progression_rejects_incomplete_pairing(self):
        with self.assertRaises(TournamentWorkflowError):
            build_next_round_matches(1, ("Team 1", "Team 2", "Team 3"))

    def test_manual_match_staging_blocks_future_round_until_latest_round_completes(self):
        with self.assertRaises(TournamentWorkflowError):
            ensure_match_round_staging_allowed(
                2,
                (
                    ExistingBracketMatchState(round_number=1, status="scheduled"),
                    ExistingBracketMatchState(round_number=1, status="completed"),
                ),
            )

    def test_manual_match_staging_blocks_backfill_after_downstream_round_exists(self):
        with self.assertRaises(TournamentWorkflowError):
            ensure_match_round_staging_allowed(
                1,
                (
                    ExistingBracketMatchState(round_number=1, status="completed"),
                    ExistingBracketMatchState(round_number=2, status="scheduled"),
                ),
            )

    def test_manual_match_staging_requires_sequential_round_creation(self):
        with self.assertRaises(TournamentWorkflowError):
            ensure_match_round_staging_allowed(
                4,
                (
                    ExistingBracketMatchState(round_number=1, status="completed"),
                    ExistingBracketMatchState(round_number=1, status="completed"),
                    ExistingBracketMatchState(round_number=2, status="completed"),
                    ExistingBracketMatchState(round_number=2, status="completed"),
                ),
            )

    def test_manual_match_staging_blocks_later_round_after_single_completed_final(self):
        with self.assertRaises(TournamentWorkflowError):
            ensure_match_round_staging_allowed(
                3,
                (ExistingBracketMatchState(round_number=2, status="completed"),),
            )

    def test_manual_match_staging_surfaces_cancelled_round_recovery_hint(self):
        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Round 1 has cancelled matches. Reset them to scheduled before staging round 2.",
        ):
            ensure_match_round_staging_allowed(
                2,
                (
                    ExistingBracketMatchState(round_number=1, status="cancelled"),
                    ExistingBracketMatchState(round_number=1, status="completed"),
                ),
            )

    def test_tournament_completion_requires_single_completed_latest_round_match(self):
        with self.assertRaises(TournamentWorkflowError):
            ensure_tournament_completion_has_final_result(
                (
                    ExistingBracketMatchState(round_number=1, status="completed"),
                    ExistingBracketMatchState(round_number=1, status="completed"),
                )
            )

        with self.assertRaises(TournamentWorkflowError):
            ensure_tournament_completion_has_final_result(
                (ExistingBracketMatchState(round_number=2, status="cancelled"),)
            )

        ensure_tournament_completion_has_final_result(
            (ExistingBracketMatchState(round_number=2, status="completed"),)
        )

    def test_tournament_completion_surfaces_cancelled_round_recovery_hint(self):
        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Round 2 has cancelled matches. Reset them to scheduled before marking the tournament completed.",
        ):
            ensure_tournament_completion_has_final_result(
                (
                    ExistingBracketMatchState(round_number=2, status="cancelled"),
                    ExistingBracketMatchState(round_number=2, status="completed"),
                )
            )

    def test_match_admin_actions_block_after_terminal_tournament_state(self):
        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Match administration is unavailable after the tournament is completed or cancelled.",
        ):
            ensure_match_admin_actions_allowed("completed")

        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Match administration is unavailable after the tournament is completed or cancelled.",
        ):
            ensure_match_admin_actions_allowed("cancelled")

        ensure_match_admin_actions_allowed("registration_closed")
        ensure_match_admin_actions_allowed("in_progress")

    def test_match_report_allowed_after_bracket_is_ready(self):
        ensure_match_report_allowed("registration_closed")
        ensure_match_report_allowed("in_progress")
        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Match results can be reported after registration is closed",
        ):
            ensure_match_report_allowed("registration_open")
        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Match administration is unavailable",
        ):
            ensure_match_report_allowed("completed")

    def test_match_schedule_enforces_future_and_bracket_order(self):
        now = datetime(2026, 7, 25, 12, 0, tzinfo=UTC)
        source_start = now + timedelta(hours=1)
        next_round_start = now + timedelta(hours=3)

        ensure_match_schedule_allowed(
            scheduled_at=now + timedelta(hours=2),
            now=now,
            source_scheduled_at=(source_start,),
            dependent_scheduled_at=(next_round_start,),
        )
        ensure_match_schedule_allowed(scheduled_at=None, now=now)

        with self.assertRaisesRegex(TournamentWorkflowError, "must be in the future"):
            ensure_match_schedule_allowed(scheduled_at=now, now=now)
        with self.assertRaisesRegex(TournamentWorkflowError, "cannot start before"):
            ensure_match_schedule_allowed(
                scheduled_at=now + timedelta(minutes=30),
                now=now,
                source_scheduled_at=(source_start,),
            )
        with self.assertRaisesRegex(TournamentWorkflowError, "cannot start after"):
            ensure_match_schedule_allowed(
                scheduled_at=now + timedelta(hours=4),
                now=now,
                dependent_scheduled_at=(next_round_start,),
            )

    def test_completed_latest_round_match_can_be_reopened(self):
        self.assertEqual(
            available_match_statuses(
                "completed",
                tournament_status="in_progress",
                current_round_number=2,
                latest_round_number=2,
            ),
            ("scheduled",),
        )
        ensure_completed_match_reopen_allowed(current_round_number=2, latest_round_number=2)

    def test_completed_match_reopen_blocks_when_later_round_exists(self):
        self.assertEqual(
            available_match_statuses(
                "completed",
                tournament_status="in_progress",
                current_round_number=1,
                latest_round_number=2,
            ),
            (),
        )
        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Completed matches in round 1 cannot be reset while round 2 matches already exist. Delete later-round matches first.",
        ):
            ensure_completed_match_reopen_allowed(current_round_number=1, latest_round_number=2)

    def test_latest_round_match_delete_allows_only_scheduled_or_cancelled(self):
        ensure_match_deletion_allowed(
            tournament_status="registration_closed",
            current_status="scheduled",
            current_round_number=2,
            latest_round_number=2,
        )
        ensure_match_deletion_allowed(
            tournament_status="in_progress",
            current_status="cancelled",
            current_round_number=2,
            latest_round_number=2,
        )
        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Only scheduled or cancelled latest-round matches can be deleted for bracket recovery.",
        ):
            ensure_match_deletion_allowed(
                tournament_status="in_progress",
                current_status="completed",
                current_round_number=2,
                latest_round_number=2,
            )

    def test_match_delete_blocks_earlier_round_or_terminal_tournament(self):
        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Only latest-round matches can be deleted for bracket recovery. Delete round 2 matches before removing round 1.",
        ):
            ensure_match_deletion_allowed(
                tournament_status="in_progress",
                current_status="scheduled",
                current_round_number=1,
                latest_round_number=2,
            )

        with self.assertRaisesRegex(
            TournamentWorkflowError,
            "Match administration is unavailable after the tournament is completed or cancelled.",
        ):
            ensure_match_deletion_allowed(
                tournament_status="completed",
                current_status="scheduled",
                current_round_number=2,
                latest_round_number=2,
            )

    def test_participant_status_validation_accepts_known_states(self):
        self.assertIn("checked_in", next_participant_statuses("registered"))
        self.assertEqual(transition_participant_status("confirmed", "disqualified"), "disqualified")

    def test_participant_status_validation_rejects_unknown_state(self):
        with self.assertRaises(TournamentWorkflowError):
            transition_participant_status("registered", "banned")

    def test_match_status_flow_supports_reopen_after_cancel(self):
        self.assertEqual(next_match_statuses("cancelled"), ("scheduled",))
        self.assertEqual(transition_match_status("cancelled", "scheduled"), "scheduled")

    def _check_round_formats_follow_actual_bracket_depth(self):
        def formats(rounds, semifinal):
            return [
                match_format_for_round(
                    round_number=number, final_round=rounds,
                    match_format="bo1", semifinal_format=semifinal, final_format="bo5",
                )
                for number in range(1, rounds + 1)
            ]

        self.assertEqual(formats(4, "bo3"), ["bo1", "bo1", "bo3", "bo5"])
        self.assertEqual(formats(2, None), ["bo1", "bo5"])
        self.assertEqual(formats(1, "bo3"), ["bo5"])

    def _check_series_score_partial_completion_reset_and_legacy_validation(self):
        def score(home, away, *, series=True, current="scheduled"):
            return resolve_match_report(
                current_status=current, home_score=home, away_score=away, note=None,
                match_format="bo5", series_score=series,
            )

        partial = score(2, 2)
        self.assertEqual((partial.status, partial.winner_side), ("live", None))
        completed = score(2, 3, current="live")
        self.assertEqual((completed.status, completed.winner_side), ("completed", "away"))
        reset = score(0, 0, current="completed")
        self.assertEqual((reset.status, reset.home_score, reset.away_score), ("scheduled", None, None))
        for home, away in ((-1, 0), (3, 3), (4, 1)):
            with self.assertRaises(TournamentWorkflowError):
                score(home, away)
        with self.assertRaises(TournamentWorkflowError):
            score(1, 0, series=False)
        with self.assertRaises(TournamentWorkflowError):
            score(2, 1, current="cancelled")

    def test_match_report_picks_winner_and_marks_completed(self):
        with self.subTest("stage formats"):
            self._check_round_formats_follow_actual_bracket_depth()
        with self.subTest("series scoring and exact result compatibility"):
            self._check_series_score_partial_completion_reset_and_legacy_validation()
        report = resolve_match_report(
            current_status="live",
            home_score=2,
            away_score=1,
            note="Upper bracket semifinal",
        )

        self.assertEqual(report.status, "completed")
        self.assertEqual(report.winner_side, "home")
        self.assertEqual(report.note, "Upper bracket semifinal")

    def test_match_report_rejects_draws(self):
        with self.assertRaises(TournamentWorkflowError):
            resolve_match_report(
                current_status="scheduled",
                home_score=1,
                away_score=1,
                note=None,
            )

    def test_invite_claim_requires_open_registration(self):
        with self.assertRaises(TournamentWorkflowError):
            ensure_invite_claimable(
                tournament_visibility="invite_only",
                tournament_status="registration_closed",
                max_uses=1,
                use_count=0,
                revoked_at=None,
                expires_at=None,
                now=datetime.now(UTC),
            )

    def test_invite_claim_rejects_expired_or_used_invite(self):
        now = datetime.now(UTC)
        with self.assertRaises(TournamentWorkflowError):
            ensure_invite_claimable(
                tournament_visibility="invite_only",
                tournament_status="registration_open",
                max_uses=1,
                use_count=1,
                revoked_at=None,
                expires_at=None,
                now=now,
            )

        with self.assertRaises(TournamentWorkflowError):
            ensure_invite_claimable(
                tournament_visibility="invite_only",
                tournament_status="registration_open",
                max_uses=2,
                use_count=0,
                revoked_at=None,
                expires_at=now - timedelta(minutes=1),
                now=now,
            )

    def test_invite_claim_accepts_active_invite_only_tournament(self):
        ensure_invite_claimable(
            tournament_visibility="invite_only",
            tournament_status="registration_open",
            max_uses=2,
            use_count=1,
            revoked_at=None,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            now=datetime.now(UTC),
        )

    def test_invite_read_activity_ignores_legacy_usage_counters(self):
        now = datetime.now(UTC)
        self.assertTrue(
            invite_is_active(
                max_uses=1,
                use_count=1,
                revoked_at=None,
                expires_at=now + timedelta(minutes=1),
                now=now,
            )
        )
        self.assertFalse(
            invite_is_active(
                max_uses=500,
                use_count=0,
                revoked_at=now,
                expires_at=None,
                now=now,
            )
        )
