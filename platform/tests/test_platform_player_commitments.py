from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError

from apps.platform_api.app.services.player_commitments import (
    PlayerCommitmentConflict,
    activate_materialized_assignment,
    active_commitments_by_user,
    create_assignment_commitments,
    ensure_commitment_dates_available,
    historical_assignment_roster_members,
    is_commitment_conflict,
    lock_commitment_users,
    reactivate_team_commitments,
    reactivate_viable_tournament_commitments,
    reconcile_player_commitments,
    release_active_commitments,
)
from apps.platform_api.app.services.tournament_teams import materialize_assignment_run_teams
from apps.platform_api.app.services.tournament_workflow import (
    TournamentWorkflowError,
    complete_locked_tournament_after_final_match,
    finalize_deadlock_assignment_with_commitments,
    generate_deadlock_auto_assignment_run_for_tournament,
    transition_tournament_status,
)
from python_packages.platform_infra.db import dispose_engine, session_factory
from python_packages.platform_infra.models import (
    AuditLog,
    DeadlockProfile,
    PlayerTournamentCommitment,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentDeadlockReadyVote,
    TournamentParticipant,
    TournamentMatch,
    TournamentTeam,
    TournamentTeamMember,
    User,
    new_uuid,
)
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


class FastAssignmentEngine:
    def solve(self, captain_rows, ready_player_rows, dream_slot_rows):
        del dream_slot_rows
        captains = sorted(captain_rows, key=lambda row: str(row["team_id"]))
        ready_players = sorted(ready_player_rows, key=lambda row: str(row["user_id"]))
        selected = ready_players[: len(captains) * 6]
        teams = []
        for team_index, captain in enumerate(captains):
            assigned = selected[team_index * 6:(team_index + 1) * 6]
            teams.append(
                {
                    "team_id": str(captain["team_id"]),
                    "team_name": str(captain.get("team_name") or f"Team {captain['team_id']}"),
                    "captain": {"user_id": str(captain["user_id"])},
                    "starter_slots": [
                        {"assigned_player": {"user_id": str(player["user_id"])}}
                        for player in assigned[:5]
                    ],
                    "reserve_slot": {
                        "assigned_player": {"user_id": str(assigned[5]["user_id"])}
                    },
                }
            )
        return SimpleNamespace(
            result_snapshot={"teams": teams},
            summary_text="Deterministic commitment concurrency fixture.",
            candidate_pool=tuple(
                SimpleNamespace(user_id=str(player["user_id"]))
                for player in ready_players
            ),
            leftovers=tuple(
                SimpleNamespace(user_id=str(player["user_id"]))
                for player in ready_players[len(selected):]
            ),
            optimization_summary=SimpleNamespace(spread=0.0, mad_percent=0.0),
        )


class PlatformPlayerCommitmentTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-commitment-{uuid4().hex[:8]}"
        await self._cleanup()

    async def asyncTearDown(self) -> None:
        await self._cleanup()
        await dispose_engine()

    async def _cleanup(self) -> None:
        async with session_factory()() as db_session:
            await db_session.execute(
                delete(Tournament).where(Tournament.slug.like(f"{self.prefix}%"))
            )
            await db_session.execute(
                delete(User).where(User.email.like(f"{self.prefix}-%@example.com"))
            )
            await db_session.commit()

    async def _seed_parallel_assignment_inputs(self) -> tuple[list[str], list[str]]:
        now = datetime.now(UTC)
        user_ids = [new_uuid() for _ in range(28)]
        tournament_ids: list[str] = []
        async with session_factory()() as db_session:
            for index, user_id in enumerate(user_ids):
                db_session.add(
                    User(
                        id=user_id,
                        email=f"{self.prefix}-player-{index:02}@example.com",
                        display_name=f"commit-{index:02}",
                    )
                )
            await db_session.flush()
            for index, user_id in enumerate(user_ids):
                db_session.add(
                    DeadlockProfile(
                        user_id=user_id,
                        rank="Eternus" if index < 4 else "Phantom",
                        subrank=max(1, 6 - (index % 6)),
                        playtime="1501-2000",
                        roles=["Carry", "Semi-Carry", "Support", "Semi-Support"],
                        pool=["Abrams", "Kelvin", "Seven"],
                        captain_priority="yes" if index < 4 else None,
                    )
                )

            for suffix in ("a", "b"):
                tournament = Tournament(
                    slug=f"{self.prefix}-{suffix}",
                    name=f"{self.prefix}-{suffix}",
                    visibility="invite_only",
                    status="registration_closed",
                    format_slug="solo",
                    teams_count=2,
                    organizer_user_id=user_ids[0],
                )
                db_session.add(tournament)
                await db_session.flush()
                tournament_ids.append(tournament.id)
                ready_round = TournamentDeadlockReadyRound(
                    tournament_id=tournament.id,
                    status="closed",
                    eligible_user_ids=user_ids,
                    initiated_by_user_id=user_ids[0],
                    closed_at=now,
                )
                db_session.add(ready_round)
                await db_session.flush()
                db_session.add(
                    TournamentDeadlockCaptainRound(
                        tournament_id=tournament.id,
                        source_ready_round_id=ready_round.id,
                        teams_count=2,
                        status="finalized",
                        initiated_by_user_id=user_ids[0],
                        closed_at=now,
                        finalized_at=now,
                    )
                )
                db_session.add_all(
                    TournamentParticipant(
                        tournament_id=tournament.id,
                        user_id=user_id,
                        status="checked_in",
                    )
                    for user_id in user_ids
                )
                db_session.add_all(
                    TournamentDeadlockReadyVote(
                        round_id=ready_round.id,
                        user_id=user_id,
                        choice="yes",
                        responded_at=now,
                    )
                    for user_id in user_ids
                )
            await db_session.commit()
        return user_ids, tournament_ids

    async def _generate_and_publish(self, tournament_id: str, actor_user_id: str) -> str:
        async with session_factory()() as db_session:
            tournament = await db_session.get(Tournament, tournament_id)
            self.assertIsNotNone(tournament)
            run_row = await generate_deadlock_auto_assignment_run_for_tournament(
                db_session,
                tournament=tournament,
                actor_user_id=actor_user_id,
            )
            run_row.status = "published"
            run_row.published_at = datetime.now(UTC)
            run_row.published_by_user_id = actor_user_id
            await db_session.commit()
            return run_row.id

    async def _finalize(self, tournament_id: str, run_id: str, actor_user_id: str):
        async with session_factory()() as db_session:
            tournament = await db_session.get(Tournament, tournament_id)
            run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertIsNotNone(tournament)
            self.assertIsNotNone(run_row)
            rebalanced, unavailable = await finalize_deadlock_assignment_with_commitments(
                db_session,
                tournament=tournament,
                run_row=run_row,
                actor_user_id=actor_user_id,
                now=datetime.now(UTC),
            )
            await db_session.commit()
            return {
                "rebalanced": rebalanced,
                "unavailable": unavailable,
                "roster_user_ids": {
                    member.user_id for member in historical_assignment_roster_members(run_row)
                },
            }

    async def _cancel_tournament(self, tournament_id: str, actor_user_id: str) -> None:
        async with session_factory()() as db_session:
            await transition_tournament_status(
                db_session,
                tournament_id=tournament_id,
                next_status="cancelled",
                now=datetime.now(UTC),
                actor_user_id=actor_user_id,
                audit_action="test.tournament.cancel",
            )
            await db_session.commit()

    async def _assert_repeat_lock_preserves_commitments(
        self, tournament_ids: list[str], first_run_id: str, actor_user_id: str
    ) -> None:
        # Compare both tournaments, including released history. Re-creating
        # even one row or replacing a later commitment must fail the test.
        statement = (
            select(
                PlayerTournamentCommitment.id,
                PlayerTournamentCommitment.tournament_id,
                PlayerTournamentCommitment.user_id,
                PlayerTournamentCommitment.team_id,
                PlayerTournamentCommitment.assignment_run_id,
                PlayerTournamentCommitment.released_at,
                PlayerTournamentCommitment.release_reason,
            )
            .where(PlayerTournamentCommitment.tournament_id.in_(tournament_ids))
            .order_by(PlayerTournamentCommitment.id)
        )
        async with session_factory()() as db:
            before = (await db.execute(statement)).all()
        repeated = await self._finalize(tournament_ids[0], first_run_id, actor_user_id)
        self.assertFalse(repeated["rebalanced"])
        self.assertEqual(repeated["unavailable"], ())
        async with session_factory()() as db:
            self.assertEqual((await db.execute(statement)).all(), before)

    async def _calendar_runs(self, *, overlap: bool) -> tuple[list[str], list[str], list[str]]:
        user_ids, tournaments = await self._seed_parallel_assignment_inputs()
        # 21:00 UTC is midnight in Moscow. One minute decides whether the
        # second tournament occupies the first one's inclusive final day.
        async with session_factory()() as db:
            first = await db.get(Tournament, tournaments[0])
            first.starts_at = datetime(2034, 1, 2, 21, tzinfo=UTC)
            first.ends_on = date(2034, 1, 4)
            second = await db.get(Tournament, tournaments[1])
            second.starts_at = (
                datetime(2034, 1, 4, 20, 59, tzinfo=UTC)
                if overlap else datetime(2034, 1, 4, 21, tzinfo=UTC)
            )
            second.ends_on = date(2034, 1, 6)
            await db.commit()
        with patch(
            "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
            FastAssignmentEngine,
        ):
            runs = [await self._generate_and_publish(t, user_ids[0]) for t in tournaments]
        return user_ids, tournaments, runs

    async def test_adjacent_rosters_share_players_and_reschedule_is_atomic(self) -> None:
        users, tournaments, runs = await self._calendar_runs(overlap=False)
        with patch(
            "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
            FastAssignmentEngine,
        ):
            first, second = await asyncio.gather(*(
                self._finalize(t, run, users[0]) for t, run in zip(tournaments, runs, strict=True)
            ))
        self.assertEqual(len(first["roster_user_ids"]), 14)
        self.assertEqual(first["roster_user_ids"], second["roster_user_ids"])
        self.assertFalse(first["rebalanced"] or second["rebalanced"])
        async with session_factory()() as db:
            for tournament_id in tournaments:
                scoped = await active_commitments_by_user(db, users, tournament_id=tournament_id)
                self.assertEqual(len(scoped), 14)
                self.assertEqual({row.tournament_id for row in scoped.values()}, {tournament_id})
            tournament = await db.get(Tournament, tournaments[0], with_for_update=True)
            with self.assertRaises(PlayerCommitmentConflict) as conflict:
                await ensure_commitment_dates_available(
                    db, tournament=tournament, starts_at=tournament.starts_at, ends_on=date(2034, 1, 5)
                )
            self.assertEqual(len(conflict.exception.commitments), 14)
            # A legacy writer bypassing preflight must still roll back the
            # parent and every child on a one-day overlap.
            with self.assertRaises(IntegrityError) as rejected:
                async with db.begin_nested():
                    await db.execute(
                        update(Tournament).where(Tournament.id == tournaments[0])
                        .values(ends_on=date(2034, 1, 5))
                    )
            self.assertTrue(is_commitment_conflict(rejected.exception))
            await db.refresh(tournament)
            self.assertEqual(tournament.ends_on, date(2034, 1, 4))
            with self.assertRaises(IntegrityError) as forged:
                async with db.begin_nested():
                    await db.execute(
                        update(PlayerTournamentCommitment)
                        .where(PlayerTournamentCommitment.tournament_id == tournament.id)
                        .values(commitment_period=Range(empty=True))
                    )
            self.assertFalse(is_commitment_conflict(forged.exception))
            new_start = datetime(2034, 1, 1, 21, tzinfo=UTC)
            await ensure_commitment_dates_available(
                db, tournament=tournament, starts_at=new_start, ends_on=tournament.ends_on
            )
            tournament.starts_at = new_start
            await db.commit()
        async with session_factory()() as db:
            periods = await db.scalars(
                select(PlayerTournamentCommitment.commitment_period)
                .where(PlayerTournamentCommitment.tournament_id == tournaments[0])
            )
            self.assertEqual(list(periods), [Range(date(2034, 1, 2), date(2034, 1, 5))] * 14)

    async def test_concurrent_old_writers_cannot_double_book_the_final_day(self) -> None:
        users, tournaments, runs = await self._calendar_runs(overlap=True)
        async with session_factory()() as first, session_factory()() as second, session_factory()() as stale:
            # Take an unlocked snapshot in a third session. Both legacy
            # writers still compete at the default READ COMMITTED isolation.
            await stale.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            run = await stale.get(TournamentDeadlockAssignmentRun, runs[1])
            last_user = max(member.user_id for member in historical_assignment_roster_members(run))
            for index, db in enumerate((first, second)):
                db.add(PlayerTournamentCommitment(
                    user_id=last_user, tournament_id=tournaments[index],
                    assignment_run_id=runs[index], team_id="1", team_name="Team 1",
                ))
            await first.flush()
            started = asyncio.Event()

            async def compete() -> None:
                started.set()
                with self.assertRaises(IntegrityError) as rejected:
                    await second.flush()
                self.assertTrue(is_commitment_conflict(rejected.exception))
                await second.rollback()

            async def finish() -> None:
                await started.wait()
                await first.commit()

            async with asyncio.timeout(15):
                await asyncio.gather(compete(), finish())

            # After the winning commit, take the usual locks. The stale
            # snapshot misses the winner, forcing exclusion on the last row.
            tournament = await stale.get(Tournament, tournaments[1], with_for_update=True)
            generation = tournament.profile_access_generation
            await stale.refresh(run, with_for_update=True)
            await lock_commitment_users(stale, users)
            self.assertIsNone(await stale.scalar(select(PlayerTournamentCommitment.id).where(
                PlayerTournamentCommitment.user_id == last_user,
            )))
            _, members = await materialize_assignment_run_teams(
                stale, tournament=tournament, run_row=run,
            )
            self.assertEqual(len(members), 14)
            self.assertCountEqual(
                [member.user_id for member in members],
                [member.user_id for member in historical_assignment_roster_members(run)],
            )
            with self.assertRaises(IntegrityError) as rejected:
                await activate_materialized_assignment(
                    stale, run_row=run, activated_at=datetime.now(UTC), member_count=len(members),
                )
            self.assertTrue(is_commitment_conflict(rejected.exception))
            await stale.rollback()
        async with session_factory()() as db:
            for table in (TournamentTeam, TournamentTeamMember):
                self.assertIsNone(
                    await db.scalar(select(table.id).where(table.tournament_id == tournaments[1]))
                )
            self.assertEqual(await db.scalar(select(Tournament.profile_access_generation).where(
                Tournament.id == tournaments[1]
            )), generation)
            self.assertEqual(
                (await db.execute(select(
                    PlayerTournamentCommitment.tournament_id, PlayerTournamentCommitment.user_id,
                ).where(PlayerTournamentCommitment.tournament_id.in_(tournaments)))).all(),
                [(tournaments[0], last_user)],
            )

    async def test_elimination_releases_immediately_and_reopen_cannot_displace_a_new_roster(self) -> None:
        users, tournaments, runs = await self._calendar_runs(overlap=True)
        with patch(
            "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
            FastAssignmentEngine,
        ):
            await self._finalize(tournaments[0], runs[0], users[0])
        now = datetime.now(UTC)
        async with session_factory()() as db:
            first = await db.get(Tournament, tournaments[0], with_for_update=True)
            member = await db.scalar(select(PlayerTournamentCommitment).where(
                PlayerTournamentCommitment.tournament_id == first.id
            ))
            player_id, team_id = member.user_id, member.team_id
            self.assertEqual(await release_active_commitments(
                db, tournament_id=first.id, team_ids=[team_id], released_at=now,
                release_reason="team_eliminated",
            ), 7)
            self.assertEqual(
                await active_commitments_by_user(db, [player_id], tournament_id=tournaments[1]), {}
            )
            await db.commit()
        await self._assert_repeat_lock_preserves_commitments(tournaments, runs[0], users[0])
        async with session_factory()() as db:
            db.add(PlayerTournamentCommitment(
                user_id=player_id, tournament_id=tournaments[1], assignment_run_id=runs[1],
                team_id="2", team_name="Team 2",
            ))
            await db.commit()
        # A replay only validates the graph. Explicit reopening still has
        # to acquire the team and must detect the new overlapping roster.
        await self._assert_repeat_lock_preserves_commitments(tournaments, runs[0], users[0])
        async with session_factory()() as db:
            await db.get(Tournament, tournaments[0], with_for_update=True)
            run = await db.get(TournamentDeadlockAssignmentRun, runs[0])
            with self.assertRaises(PlayerCommitmentConflict):
                await reactivate_team_commitments(db, run_row=run, team_id=team_id, activated_at=now)
            await db.commit()
        async with session_factory()() as db:
            commitments = await active_commitments_by_user(db, users, tournament_id=tournaments[0])
            self.assertEqual(len(commitments), 8)
            self.assertEqual(commitments[player_id].tournament_id, tournaments[1])
            first = await db.get(Tournament, tournaments[0], with_for_update=True)
            final = await db.scalar(select(TournamentMatch).where(
                TournamentMatch.tournament_id == first.id
            ).with_for_update())
            home_wins = final.home_team_id != team_id
            final.status = "completed"
            final.winner_side = "home" if home_wins else "away"
            final.winner_team_id = final.home_team_id if home_wins else final.away_team_id
            final.home_score, final.away_score = (1, 0) if home_wins else (0, 1)
            completed = await complete_locked_tournament_after_final_match(
                db, tournament=first, now=now, actor_user_id=users[0]
            )
            self.assertEqual(completed.released_commitments, 7)
            await db.commit()
        await self._assert_repeat_lock_preserves_commitments(tournaments, runs[0], users[0])

    async def test_snapshot_survives_moderation_and_is_erased_on_hard_deletion(self) -> None:
        users, tournaments = await self._seed_parallel_assignment_inputs()
        removed, replaced, retained = users[1:4]
        snapshot = {user_id: {"rank": "Eternus"} for user_id in (removed, replaced, retained)}
        async with session_factory()() as db:
            await db.execute(
                update(TournamentDeadlockReadyRound)
                .where(TournamentDeadlockReadyRound.tournament_id.in_(tournaments))
                .values(profile_snapshot=snapshot)
            )
            await db.execute(
                update(TournamentParticipant).where(TournamentParticipant.user_id == removed)
                .values(status="withdrawn")
            )
            await db.execute(delete(TournamentDeadlockReadyVote).where(
                TournamentDeadlockReadyVote.user_id == removed
            ))
            self.assertEqual(
                list(await db.scalars(select(TournamentDeadlockReadyRound.profile_snapshot).where(
                    TournamentDeadlockReadyRound.tournament_id.in_(tournaments)
                ))),
                [snapshot, snapshot],
            )
            await db.execute(delete(User).where(User.id == removed))
            await db.execute(delete(TournamentParticipant).where(
                TournamentParticipant.tournament_id == tournaments[0],
                TournamentParticipant.user_id == replaced,
            ))
            db.add(TournamentParticipant(tournament_id=tournaments[0], user_id=replaced))
            await db.commit()
        async with session_factory()() as db:
            frozen = dict((await db.execute(select(
                TournamentDeadlockReadyRound.tournament_id,
                TournamentDeadlockReadyRound.profile_snapshot,
            ).where(TournamentDeadlockReadyRound.tournament_id.in_(tournaments)))).all())
            self.assertEqual(frozen[tournaments[0]], {retained: snapshot[retained]})
            self.assertEqual(frozen[tournaments[1]], {
                retained: snapshot[retained], replaced: snapshot[replaced],
            })

    async def test_generation_rechecks_status_after_stale_tournament_read(self) -> None:
        user_ids, tournament_ids = await self._seed_parallel_assignment_inputs()
        tournament_id = tournament_ids[0]

        async with session_factory()() as stale_session:
            stale_tournament = await stale_session.get(Tournament, tournament_id)
            self.assertIsNotNone(stale_tournament)
            await self._cancel_tournament(tournament_id, user_ids[0])

            with patch(
                "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
                FastAssignmentEngine,
            ), self.assertRaises(HTTPException) as raised:
                await generate_deadlock_auto_assignment_run_for_tournament(
                    stale_session,
                    tournament=stale_tournament,
                    actor_user_id=user_ids[0],
                )
            self.assertEqual(raised.exception.status_code, 409)
            await stale_session.rollback()

        async with session_factory()() as db_session:
            run_count = await db_session.scalar(
                select(func.count(TournamentDeadlockAssignmentRun.id)).where(
                    TournamentDeadlockAssignmentRun.tournament_id == tournament_id
                )
            )
        self.assertEqual(run_count, 0)

    async def test_roster_lock_rechecks_status_after_stale_tournament_read(self) -> None:
        user_ids, tournament_ids = await self._seed_parallel_assignment_inputs()
        tournament_id = tournament_ids[0]
        with patch(
            "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
            FastAssignmentEngine,
        ):
            run_id = await self._generate_and_publish(tournament_id, user_ids[0])

        async with session_factory()() as stale_session:
            stale_tournament = await stale_session.get(Tournament, tournament_id)
            run_row = await stale_session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertIsNotNone(stale_tournament)
            self.assertIsNotNone(run_row)
            await self._cancel_tournament(tournament_id, user_ids[0])

            with self.assertRaises(TournamentWorkflowError):
                await finalize_deadlock_assignment_with_commitments(
                    stale_session,
                    tournament=stale_tournament,
                    run_row=run_row,
                    actor_user_id=user_ids[0],
                    now=datetime.now(UTC),
                )
            await stale_session.rollback()

        async with session_factory()() as db_session:
            active_commitment_count = await db_session.scalar(
                select(func.count(PlayerTournamentCommitment.id)).where(
                    PlayerTournamentCommitment.tournament_id == tournament_id,
                    PlayerTournamentCommitment.released_at.is_(None),
                )
            )
            final_run = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
        self.assertEqual(active_commitment_count, 0)
        self.assertIsNotNone(final_run)
        self.assertEqual(final_run.status, "published")

    async def test_manual_handoff_graph_failure_rolls_back_every_roster_write(self) -> None:
        user_ids, tournament_ids = await self._seed_parallel_assignment_inputs()
        tournament_id = tournament_ids[0]
        with patch(
            "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
            FastAssignmentEngine,
        ):
            run_id = await self._generate_and_publish(tournament_id, user_ids[0])

        async with session_factory()() as db_session:
            tournament = await db_session.get(Tournament, tournament_id)
            run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertIsNotNone(tournament)
            self.assertIsNotNone(run_row)
            with patch(
                "apps.platform_api.app.services.tournament_workflow.create_full_bracket_graph",
                side_effect=TournamentWorkflowError("simulated graph failure"),
            ), self.assertRaises(TournamentWorkflowError):
                await finalize_deadlock_assignment_with_commitments(
                    db_session,
                    tournament=tournament,
                    run_row=run_row,
                    actor_user_id=user_ids[0],
                    now=datetime.now(UTC),
                )
            await db_session.rollback()

        async with session_factory()() as db_session:
            failed_run = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertIsNotNone(failed_run)
            self.assertEqual(failed_run.status, "published")
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(TournamentTeam)
                    .where(TournamentTeam.tournament_id == tournament_id)
                ),
                0,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(TournamentTeamMember)
                    .where(TournamentTeamMember.tournament_id == tournament_id)
                ),
                0,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(PlayerTournamentCommitment)
                    .where(PlayerTournamentCommitment.tournament_id == tournament_id)
                ),
                0,
            )
            persisted_tournament = await db_session.get(Tournament, tournament_id)
            self.assertIsNotNone(persisted_tournament)
            self.assertEqual(persisted_tournament.bracket_revision, 0)
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(TournamentMatch)
                    .where(TournamentMatch.tournament_id == tournament_id)
                ),
                0,
            )

    async def test_manual_handoff_is_idempotent_and_seeds_the_full_graph_once(self) -> None:
        user_ids, tournament_ids = await self._seed_parallel_assignment_inputs()
        tournament_id = tournament_ids[0]
        with patch(
            "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
            FastAssignmentEngine,
        ):
            run_id = await self._generate_and_publish(tournament_id, user_ids[0])
            first = await self._finalize(tournament_id, run_id, user_ids[0])
            second = await self._finalize(tournament_id, run_id, user_ids[0])

        self.assertFalse(first["rebalanced"])
        self.assertFalse(second["rebalanced"])
        async with session_factory()() as db_session:
            persisted_tournament = await db_session.get(Tournament, tournament_id)
            self.assertIsNotNone(persisted_tournament)
            self.assertEqual(persisted_tournament.bracket_revision, 1)
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(TournamentMatch)
                    .where(TournamentMatch.tournament_id == tournament_id)
                ),
                1,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(TournamentTeam)
                    .where(TournamentTeam.tournament_id == tournament_id)
                ),
                2,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(PlayerTournamentCommitment)
                    .where(
                        PlayerTournamentCommitment.tournament_id == tournament_id,
                        PlayerTournamentCommitment.released_at.is_(None),
                    )
                ),
                14,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(AuditLog)
                    .where(
                        AuditLog.subject_id == tournament_id,
                        AuditLog.action == "match.seed_opening_round.deadlock_lock",
                    )
                ),
                1,
            )

    async def test_repeating_owner_lock_repairs_legacy_locked_roster_without_revision_duplication(
        self,
    ) -> None:
        user_ids, tournament_ids = await self._seed_parallel_assignment_inputs()
        tournament_id = tournament_ids[0]
        with patch(
            "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
            FastAssignmentEngine,
        ):
            run_id = await self._generate_and_publish(tournament_id, user_ids[0])

        now = datetime.now(UTC)
        async with session_factory()() as db_session:
            tournament = await db_session.get(Tournament, tournament_id)
            run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertIsNotNone(tournament)
            self.assertIsNotNone(run_row)
            run_row.status = "locked"
            run_row.published_at = now
            run_row.published_by_user_id = user_ids[0]
            run_row.locked_at = now
            run_row.locked_by_user_id = user_ids[0]
            await materialize_assignment_run_teams(
                db_session,
                tournament=tournament,
                run_row=run_row,
                now=now,
            )
            await create_assignment_commitments(
                db_session,
                run_row=run_row,
                activated_at=now,
            )
            await db_session.commit()

        await self._finalize(tournament_id, run_id, user_ids[0])
        async with session_factory()() as db_session:
            persisted_tournament = await db_session.get(Tournament, tournament_id)
            self.assertIsNotNone(persisted_tournament)
            self.assertEqual(persisted_tournament.bracket_revision, 1)
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(TournamentMatch)
                    .where(TournamentMatch.tournament_id == tournament_id)
                ),
                1,
            )

    async def test_competing_handoffs_share_one_locked_graph_and_revision(self) -> None:
        user_ids, tournament_ids = await self._seed_parallel_assignment_inputs()
        tournament_id = tournament_ids[0]
        with patch(
            "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
            FastAssignmentEngine,
        ):
            run_id = await self._generate_and_publish(tournament_id, user_ids[0])
            results = await asyncio.gather(
                self._finalize(tournament_id, run_id, user_ids[0]),
                self._finalize(tournament_id, run_id, user_ids[0]),
            )

        self.assertEqual(len(results), 2)
        async with session_factory()() as db_session:
            persisted_tournament = await db_session.get(Tournament, tournament_id)
            self.assertIsNotNone(persisted_tournament)
            self.assertEqual(persisted_tournament.bracket_revision, 1)
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(TournamentMatch)
                    .where(TournamentMatch.tournament_id == tournament_id)
                ),
                1,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(func.count())
                    .select_from(PlayerTournamentCommitment)
                    .where(
                        PlayerTournamentCommitment.tournament_id == tournament_id,
                        PlayerTournamentCommitment.released_at.is_(None),
                    )
                ),
                14,
            )

    async def test_parallel_finalization_builds_disjoint_complete_rosters(self) -> None:
        user_ids, tournament_ids = await self._seed_parallel_assignment_inputs()
        with patch(
            "apps.platform_api.app.services.tournament_workflow.AutoAssignmentEngine",
            FastAssignmentEngine,
        ):
            run_ids = [
                await self._generate_and_publish(tournament_id, user_ids[0])
                for tournament_id in tournament_ids
            ]

            first, second = await asyncio.gather(
                self._finalize(tournament_ids[0], run_ids[0], user_ids[0]),
                self._finalize(tournament_ids[1], run_ids[1], user_ids[0]),
            )

        self.assertEqual(len(first["roster_user_ids"]), 14)
        self.assertEqual(len(second["roster_user_ids"]), 14)
        self.assertTrue(first["roster_user_ids"].isdisjoint(second["roster_user_ids"]))
        self.assertEqual(
            {first["rebalanced"], second["rebalanced"]},
            {False, True},
        )

        async with session_factory()() as db_session:
            active_commitments = (
                await db_session.scalars(
                    select(PlayerTournamentCommitment).where(
                        PlayerTournamentCommitment.tournament_id.in_(tournament_ids),
                        PlayerTournamentCommitment.released_at.is_(None),
                    )
                )
            ).all()
            self.assertEqual(len(active_commitments), 28)
            self.assertEqual(
                len({commitment.user_id for commitment in active_commitments}),
                28,
            )
            per_tournament = dict(
                (
                    await db_session.execute(
                        select(
                            PlayerTournamentCommitment.tournament_id,
                            func.count(),
                        )
                        .where(
                            PlayerTournamentCommitment.tournament_id.in_(tournament_ids),
                            PlayerTournamentCommitment.released_at.is_(None),
                        )
                        .group_by(PlayerTournamentCommitment.tournament_id)
                    )
                ).all()
            )
            self.assertEqual(per_tournament, {tournament_id: 14 for tournament_id in tournament_ids})

            cancelled = await db_session.get(Tournament, tournament_ids[0])
            self.assertIsNotNone(cancelled)
            cancelled.status = "cancelled"
            reconciliation = await reconcile_player_commitments(
                db_session,
                now=datetime.now(UTC),
            )
            self.assertEqual(reconciliation.terminal_released, 14)
            remaining_active = await db_session.scalar(
                select(func.count())
                .select_from(PlayerTournamentCommitment)
                .where(
                    PlayerTournamentCommitment.tournament_id.in_(tournament_ids),
                    PlayerTournamentCommitment.released_at.is_(None),
                )
            )
            self.assertEqual(int(remaining_active or 0), 14)
            await db_session.commit()
        await self._assert_repeat_lock_preserves_commitments(tournament_ids, run_ids[0], user_ids[0])
        async with session_factory()() as db_session:
            cancelled = await db_session.get(Tournament, tournament_ids[0], with_for_update=True)
            cancelled.status = "in_progress"
            reactivated = await reactivate_viable_tournament_commitments(
                db_session,
                tournament_id=tournament_ids[0],
                activated_at=datetime.now(UTC),
            )
            self.assertEqual(reactivated, 14)
            await release_active_commitments(
                db_session,
                tournament_id=tournament_ids[1],
                released_at=datetime.now(UTC),
                release_reason="test_cleanup",
            )
            await release_active_commitments(
                db_session,
                tournament_id=tournament_ids[0],
                released_at=datetime.now(UTC),
                release_reason="test_cleanup",
            )
            await db_session.commit()


if __name__ == "__main__":
    unittest.main()
