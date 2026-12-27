from __future__ import annotations

import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from itertools import permutations
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import Select, String, any_, cast, delete, event, func, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import with_loader_criteria

from apps.platform_api.app.api.routes.tournaments import (
    build_tournament_bracket_response,
    build_tournament_workspace_detail_bracket_response,
    publish_deadlock_auto_assignment_run,
)
from apps.platform_api.app.services import player_commitments, tournament_workflow
from apps.platform_api.app.services.player_commitments import activate_materialized_assignment
from apps.platform_api.app.services.tournament_teams import (
    TournamentTeamMaterializationError,
    load_tournament_team_state,
    materialize_assignment_run_teams,
)
from apps.platform_api.app.services.tournament_workflow import (
    finalize_deadlock_assignment_with_commitments,
    generate_deadlock_auto_assignment_run_for_tournament,
)
from python_packages.platform_domain.tournaments import TournamentWorkflowError
from python_packages.platform_infra.db import dispose_engine, session_factory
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
    TournamentTeam,
    TournamentTeamMember,
    User,
    new_uuid,
)
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


def _assignment_guards(run, *, other_only: bool = False):
    source = player_commitments._assignment_roster(run.tournament_id, run.id)
    original = source.subquery()
    outer = (
        select(
            func.count(func.distinct(original.c.user_id)),
            func.count(PlayerTournamentCommitment.id),
        )
        .select_from(original)
        .outerjoin(
            PlayerTournamentCommitment,
            (PlayerTournamentCommitment.user_id == original.c.user_id)
            & PlayerTournamentCommitment.released_at.is_(None)
            & PlayerTournamentCommitment.commitment_period.overlaps(original.c.commitment_period),
        )
    )
    roster = source.cte()
    users = select(roster.c.user_id)
    active = select(PlayerTournamentCommitment.user_id).where(
        PlayerTournamentCommitment.released_at.is_(None),
        player_commitments.commitment_overlaps(PlayerTournamentCommitment, run.tournament_id),
    )
    size = select(func.count(func.distinct(roster.c.user_id))).scalar_subquery()
    user_ids = cast(select(func.array_agg(roster.c.user_id)).scalar_subquery(), ARRAY(String(36)))
    statements = {
        "outer": outer,
        "intersect": select(size, users.intersect(active).exists()),
        "array": select(size, active.where(PlayerTournamentCommitment.user_id == any_(user_ids)).exists()),
    }
    if other_only:
        # Simulate the last uncommitted roster on the read-only post-lock
        # fixture. Keep this exclusion out of all production decisions.
        other = with_loader_criteria(
            PlayerTournamentCommitment, PlayerTournamentCommitment.tournament_id != run.tournament_id
        )
        return {key: stmt.options(other) for key, stmt in statements.items()}
    return statements


def assignment_activation_statements(
    run, *, activated_at: datetime, member_count: int
) -> dict[str, tuple[Select, ...]]:
    """Build the two activation arms for disposable, rollback-only comparisons.

    The baseline insert requires a successful (member_count, False) guard.
    The fused statement returns (roster_size, has_overlap, inserted_count).
    """
    guard = _assignment_guards(run)["array"].execution_options(assignment_lock_stage="guard")
    roster = player_commitments._assignment_roster(run.tournament_id, run.id).subquery()
    inserted = player_commitments._assignment_insert(roster, activated_at).returning(
        PlayerTournamentCommitment.id
    ).cte()
    count = select(func.count()).select_from(inserted).execution_options(assignment_lock_stage="activate")
    fused = player_commitments._assignment_activation(run, activated_at=activated_at, member_count=member_count)
    return {"baseline": (guard, count), "fused": (fused,)}


async def compare_assignment_guards(
    session: AsyncSession, tournament_id: str, *, after_lock: bool, order: int, other_only: bool = False
) -> dict[str, float]:
    """Compare read-only guards on one disposable 64-team fixture snapshot."""
    if other_only and not after_lock:
        raise ValueError("The other-commitments diagnostic requires a locked fixture")
    run = (await session.execute(
        select(TournamentDeadlockAssignmentRun.id, TournamentDeadlockAssignmentRun.tournament_id)
        .where(
            TournamentDeadlockAssignmentRun.tournament_id == tournament_id,
            TournamentDeadlockAssignmentRun.status == ("locked" if after_lock else "published"),
        )
    )).one()
    statements = _assignment_guards(run, other_only=other_only)
    orders = tuple(permutations(statements))
    timings = {}
    for arm in orders[order % len(orders)]:
        started = perf_counter()
        count, conflict = (await session.execute(statements[arm])).one()
        timings[arm] = (perf_counter() - started) * 1000
        if count != 448 or bool(conflict) != (after_lock and not other_only):
            raise AssertionError("Unexpected disposable roster or commitment state")
    return timings


@asynccontextmanager
async def _capture_roster_sql(db_session, *, published_members=None):
    statements = []

    def capture(_conn, _cursor, statement, parameters, _context, executemany):
        sql = " ".join(statement.lower().split())
        if published_members and sql.startswith("insert into platform.tournament_team_members "):
            if [len(array) for array in parameters[1:]] != [published_members] * 8:
                raise AssertionError("Expected one equal-length array per roster field")
        statements.append((sql, len(parameters), executemany))

    connection = (await db_session.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(connection, "before_cursor_execute", capture)


class PlatformTournamentTeamMaterializationTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-team-state-{uuid4().hex[:8]}"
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

    async def _seed_materialized_run(
        self, *, generate: bool = False, wave: str = ""
    ) -> tuple[str, str, list[str]]:
        now = datetime.now(UTC)
        teams_count = 64 if wave else (2 if generate else 1)
        user_ids = [new_uuid() for _ in range(500 if wave else teams_count * 7)]
        async with session_factory()() as db_session:
            db_session.add_all(
                User(
                    id=user_id,
                    email=f"{self.prefix}-{wave}{index}@example.com",
                    display_name=f"Team player {index}",
                )
                for index, user_id in enumerate(user_ids)
            )
            await db_session.flush()
            tournament = Tournament(
                slug=f"{self.prefix}-cup{wave}",
                name=f"{self.prefix} Cup{wave}",
                visibility="public",
                status="registration_closed",
                format_slug="solo",
                teams_count=teams_count,
                organizer_user_id=user_ids[0],
            )
            db_session.add(tournament)
            await db_session.flush()
            ready_round = TournamentDeadlockReadyRound(
                tournament_id=tournament.id,
                status="closed",
                eligible_user_ids=user_ids,
                initiated_by_user_id=user_ids[0],
                closed_at=now,
            )
            db_session.add(ready_round)
            await db_session.flush()
            captain_round = TournamentDeadlockCaptainRound(
                tournament_id=tournament.id,
                source_ready_round_id=ready_round.id,
                teams_count=teams_count,
                status="finalized",
                initiated_by_user_id=user_ids[0],
                closed_at=now,
                finalized_at=now,
            )
            db_session.add(captain_round)
            await db_session.flush()
            if generate:
                db_session.add_all([
                    PlayerProfile(
                        user_id=user_ids[0], display_name="Captain", captain_team_name="Orbit"
                    ),
                    DeadlockDreamSlot(user_id=user_ids[0], slot_number=1, desired_heroes=["Abrams"]),
                ])
                for index, user_id in enumerate(user_ids):
                    if wave and index:
                        db_session.add(PlayerProfile(user_id=user_id, display_name=f"Player {index}"))
                    db_session.add_all([
                        DeadlockProfile(
                            user_id=user_id,
                            rank="Eternus" if index < teams_count else "Phantom",
                            subrank=6,
                            playtime="1501-2000",
                            captain_priority="yes" if index < teams_count else None,
                            roles=["Carry", "Semi-Carry", "Support", "Semi-Support"],
                            pool=["Abrams", "Kelvin", "Seven"],
                        ),
                        TournamentParticipant(
                            tournament_id=tournament.id, user_id=user_id, status="checked_in"
                        ),
                        TournamentDeadlockReadyVote(
                            round_id=ready_round.id, user_id=user_id, choice="yes", responded_at=now
                        ),
                    ])
                run_row = await generate_deadlock_auto_assignment_run_for_tournament(
                    db_session, tournament=tournament, actor_user_id=user_ids[0]
                )
                generation = select(Tournament.profile_access_generation).where(
                    Tournament.id == tournament.id
                )
                before = await db_session.scalar(generation)
                with patch.object(TournamentTeamMember, "__init__") as member_init:
                    async with _capture_roster_sql(
                        db_session, published_members=teams_count * 7
                    ) as statements:
                        await publish_deadlock_auto_assignment_run(
                            tournament.slug,
                            run_row.id,
                            auth_session=SimpleNamespace(user=SimpleNamespace(id=user_ids[0]), now=now),
                            db_session=db_session,
                        )
                    member_init.assert_not_called()
                self.assertEqual(await db_session.scalar(generation), before + teams_count * 7)
                for table in ("tournament_teams", "tournament_team_members"):
                    inserts = [
                        row for row in statements if row[0].startswith(f"insert into platform.{table} ")
                    ]
                    self.assertEqual(len(inserts), 1)
                    sql, binds, many = inserts[0]
                    if table == "tournament_team_members":
                        self.assertEqual((binds, many), (9, False))
                        self.assertIn("from unnest(", sql)
                        self.assertEqual(sql.count("::integer[]"), 2)
                        self.assertEqual(sql.count("::float[]"), 1)
                        self.assertEqual(sql.count("::varchar[]"), 5)
                        self.assertIn("gen_random_uuid()", sql)
                    else:
                        self.assertIn("), (", sql)
                    self.assertFalse(any(
                        sql.startswith(f"delete from platform.{table} ") for sql, _, _ in statements
                    ))
                return tournament.id, run_row.id, user_ids

            run_row = TournamentDeadlockAssignmentRun(
                tournament_id=tournament.id,
                source_captain_round_id=captain_round.id,
                source_ready_round_id=ready_round.id,
                created_by_user_id=user_ids[0],
                status="published",
                published_at=now,
                published_by_user_id=user_ids[0],
                summary_text="Normalized team state fixture.",
                result_snapshot={
                    "teams": [
                        {
                            "team_id": "1",
                            "team_name": "The Normalized Five",
                            "starter_strength": 5900.0,
                            "starter_average_strength": 1180.0,
                            "captain": {
                                "user_id": user_ids[0],
                                "rank": "Oracle",
                                "subrank": 3,
                                "strength": 1200.0,
                                "assigned_role": "Carry",
                            },
                            "starter_slots": [
                                {
                                    "slot_number": index,
                                    "assigned_role": "Support",
                                    "assigned_player": {
                                        "user_id": user_id,
                                        "rank": "Ascendant",
                                        "subrank": 2,
                                        "strength": 1100.0 + index,
                                    },
                                }
                                for index, user_id in enumerate(user_ids[1:6], start=1)
                            ],
                            "reserve_slot": {
                                "assigned_player": {
                                    "user_id": user_ids[6],
                                    "rank": "Phantom",
                                    "subrank": 1,
                                    "strength": 900.0,
                                }
                            },
                        }
                    ],
                    "optimization_summary": {"source": "fixture"},
                    "preference_metrics": {"starter_slots_total": 5},
                },
                candidate_pool_user_ids=user_ids,
                leftover_user_ids=[],
            )
            db_session.add(run_row)
            await db_session.flush()
            await materialize_assignment_run_teams(
                db_session,
                tournament=tournament,
                run_row=run_row,
                now=now,
            )
            await db_session.commit()
            return tournament.id, run_row.id, user_ids

    async def test_materialization_preserves_snapshot_and_live_api_uses_rows(self) -> None:
        tournament_id, run_id, user_ids = await self._seed_materialized_run()

        async with session_factory()() as db_session:
            run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            tournament = await db_session.get(Tournament, tournament_id)
            self.assertIsNotNone(run_row)
            self.assertIsNotNone(tournament)
            team_rows, member_rows = await load_tournament_team_state(
                db_session,
                tournament_id=tournament_id,
                include_members=True,
            )
            self.assertEqual(len(team_rows), 1)
            self.assertEqual(len(member_rows), 7)
            self.assertEqual(team_rows[0].team_key, "1")
            self.assertEqual(team_rows[0].name, "The Normalized Five")
            self.assertEqual(team_rows[0].captain_user_id, user_ids[0])
            self.assertEqual(team_rows[0].starter_strength, 5900.0)
            self.assertEqual(team_rows[0].starter_average_strength, 1180.0)
            self.assertEqual(
                [(member.roster_role, member.slot_number) for member in member_rows],
                [
                    ("captain", 0),
                    ("starter", 1),
                    ("starter", 2),
                    ("starter", 3),
                    ("starter", 4),
                    ("starter", 5),
                    ("substitute", 6),
                ],
            )
            self.assertEqual(member_rows[0].assigned_role, "Carry")
            self.assertEqual(member_rows[0].strength, 1200.0)
            self.assertEqual(member_rows[0].rank, "Oracle")
            self.assertEqual(member_rows[0].subrank, 3)
            self.assertEqual(member_rows[1].assigned_role, "Support")
            self.assertEqual(member_rows[1].strength, 1101.0)
            self.assertEqual(member_rows[-1].strength, 900.0)
            self.assertEqual(member_rows[-1].rank, "Phantom")
            self.assertEqual(
                {member.user_id for member in member_rows},
                set(user_ids),
            )
            self.assertEqual(run_row.result_snapshot["teams"][0]["team_name"], "The Normalized Five")

            changed_snapshot = dict(run_row.result_snapshot)
            changed_snapshot["teams"] = [
                {**changed_snapshot["teams"][0], "team_name": "Historical Rewrite"}
            ]
            run_row.result_snapshot = changed_snapshot
            await db_session.commit()

            tournament = await db_session.get(Tournament, tournament_id)
            bracket = await build_tournament_bracket_response(
                db_session,
                tournament=tournament,
                auth_session=None,
                include_team_members=True,
            )
            self.assertEqual(bracket.teams[0].id, "1")
            self.assertEqual(bracket.teams[0].name, "The Normalized Five")
            self.assertEqual(bracket.teams[0].captain_id, user_ids[0])
            self.assertEqual(len(bracket.teams[0].members), 7)
            self.assertTrue(bracket.teams[0].members[-1].is_substitute)

            workspace_bracket = await build_tournament_workspace_detail_bracket_response(
                db_session,
                tournament=tournament,
                can_manage=False,
            )
            self.assertEqual(workspace_bracket.teams[0].name, "The Normalized Five")

    async def test_materialization_is_idempotent_without_duplicate_rows(self) -> None:
        tournament_id, run_id, users = await self._seed_materialized_run()

        async with session_factory()() as db_session:
            tournament = await db_session.get(Tournament, tournament_id)
            run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertIsNotNone(tournament)
            self.assertIsNotNone(run_row)
            before = tournament.profile_access_generation
            teams, members = await materialize_assignment_run_teams(
                db_session,
                tournament=tournament,
                run_row=run_row,
                now=datetime.now(UTC),
            )
            await db_session.commit()
            self.assertEqual(len(teams), 1)
            self.assertEqual([member.user_id for member in members], users)
            self.assertFalse(any(isinstance(row, TournamentTeamMember) for row in members))
            self.assertEqual(await db_session.scalar(select(Tournament.profile_access_generation).where(
                Tournament.id == tournament_id
            )), before + 14)
            self.assertEqual(
                await db_session.scalar(
                    select(func.count()).select_from(TournamentTeam).where(
                        TournamentTeam.tournament_id == tournament_id
                    )
                ),
                1,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(func.count()).select_from(TournamentTeamMember).where(
                        TournamentTeamMember.tournament_id == tournament_id
                    )
                ),
                7,
            )

        await self._check_member_repair(tournament_id, run_id, users)
        await self._cleanup()
        await self._check_published_roster_handoff()
        await self._cleanup()
        await self._check_concurrent_locks()

    async def _check_member_repair(self, tournament_id, run_id, users) -> None:
        async with session_factory()() as db:
            tournament = await db.get(Tournament, tournament_id, with_for_update=True)
            run = await db.get(TournamentDeadlockAssignmentRun, run_id)
            run.result_snapshot = {"teams": [
                {"team_id": "1", "starter_slots": [{
                    "slot_number": 3,
                    "assigned_player": {"user_id": users[0], "strength": 42.375},
                }]},
                {"team_id": "2"},
            ]}

            async def materialize(reuse=True):
                return await materialize_assignment_run_teams(
                    db, tournament=tournament, run_row=run, reuse_published=reuse,
                )

            member = TournamentTeamMember
            where = member.tournament_id == tournament_id
            fields = select(
                member.id, member.created_at, member.updated_at, member.team_id, member.user_id,
                member.slot_number, member.roster_role, member.assigned_role,
                member.strength, member.rank, member.subrank,
            ).where(where)
            teams, records = await materialize(reuse=False)
            self.assertEqual(records, ((users[0], 3, "starter", None, 42.375, None, None),))
            for change in (
                {"team_id": teams[1].id}, {"user_id": users[1]}, {"slot_number": 2},
                {"slot_number": 6, "roster_role": "substitute"},
                {"assigned_role": "Support"}, {"strength": 42.3751},
                {"rank": "Oracle"}, {"subrank": 1},
            ):
                with self.subTest(change=change):
                    previous = teams[0].id
                    await db.execute(update(member).where(where).values(**change))
                    teams, repaired = await materialize()
                    self.assertNotEqual(teams[0].id, previous)
                    self.assertEqual(repaired, records)
                    row = (await db.execute(fields)).one()
                    self.assertEqual(UUID(row.id).version, 4)
                    self.assertEqual(str(UUID(row.id)), row.id)
                    self.assertIsNotNone(row.created_at)
                    self.assertIsNotNone(row.updated_at)
                    self.assertEqual(row[3:], (teams[0].id, *records[0]))

            # The database matches but a previously loaded object is stale.
            await db.execute(update(member).where(where).values(rank="Oracle"))
            loaded = await db.scalar(select(member).where(where))
            await db.execute(
                update(member).where(where).values(rank=None).execution_options(synchronize_session=False)
            )
            self.assertEqual(loaded.rank, "Oracle")
            self.assertEqual(await materialize(), (teams, records))
            self.assertIsNone(loaded.rank)

            # An unflushed replacement must participate in the locked comparison.
            await db.delete(loaded)
            await db.flush()
            pending = member(tournament_id=tournament_id, team_id=teams[0].id, **records[0]._asdict())
            db.add(pending)
            self.assertIn(pending, db.new)
            self.assertEqual(await materialize(), (teams, records))
            self.assertIs(await db.get(member, pending.id), pending)

            run.result_snapshot = {"teams": [{"team_id": "1"}]}
            async with _capture_roster_sql(db) as statements:
                _, empty = await materialize()
            self.assertEqual(empty, ())
            self.assertFalse(any(
                sql.startswith("insert into platform.tournament_team_members ")
                for sql, _, _ in statements
            ))
            await db.rollback()

    async def _published_wave(self, key):
        tournament_id, run_id, users = await self._seed_materialized_run(generate=True, wave=key)
        # Keep the published roster out of the locking sessions' identity maps.
        async with session_factory()() as session:
            teams, members = await load_tournament_team_state(session, tournament_id=tournament_id)
            self.assertEqual((len(teams), len(members)), (64, 448))
            by_id = {team.id: team for team in teams}
            expected = {(m.user_id, by_id[m.team_id].team_key, by_id[m.team_id].name) for m in members}
            return tournament_id, run_id, users, expected

    async def _check_assignment_eligibility(self, fixtures) -> None:
        (tournament_id, run_id, users, _), (other_id, other_run, _, _) = fixtures
        now = datetime.now(UTC)
        async with session_factory()() as session:
            run = await session.get(TournamentDeadlockAssignmentRun, run_id)
            round_id = run.source_ready_round_id
            # One no vote with a yes elsewhere in the same tournament, two
            # inactive players with active memberships in a different one.
            await session.execute(update(TournamentDeadlockReadyVote).where(
                TournamentDeadlockReadyVote.round_id == round_id,
                TournamentDeadlockReadyVote.user_id == users[1],
            ).values(choice="no"))
            other_round = TournamentDeadlockReadyRound(
                tournament_id=tournament_id, status="closed", closed_at=now,
                eligible_user_ids=[users[1]], initiated_by_user_id=users[0],
            )
            session.add(other_round)
            await session.flush()
            session.add(TournamentDeadlockReadyVote(
                round_id=other_round.id, user_id=users[1], choice="yes", responded_at=now,
            ))
            for uid, state in zip(users[2:4], ("withdrawn", "disqualified"), strict=True):
                await session.execute(update(TournamentParticipant).where(
                    TournamentParticipant.tournament_id == tournament_id,
                    TournamentParticipant.user_id == uid,
                ).values(status=state))
                session.add(TournamentParticipant(tournament_id=other_id, user_id=uid, status="checked_in"))
            await session.execute(update(User).where(User.id == users[4]).values(
                tournament_banned_at=now, tournament_ban_reason="Fixture exclusion"
            ))
            await session.execute(delete(DeadlockProfile).where(DeadlockProfile.user_id == users[5]))
            await session.execute(delete(PlayerProfile).where(PlayerProfile.user_id == users[6]))
            for uid, released in zip(users[7:9], (False, True), strict=True):
                session.add(PlayerTournamentCommitment(
                    user_id=uid, tournament_id=other_id, assignment_run_id=other_run,
                    team_id="1", team_name="Other", activated_at=now,
                    released_at=now if released else None,
                    release_reason="team_eliminated" if released else None,
                ))
            await session.flush()
            ready = await tournament_workflow.deadlock_ready_user_ids_for_round(
                session, tournament_id=tournament_id, round_id=round_id
            )
            expected_ready = set(users) - set(users[1:5])
            self.assertEqual(ready, tuple(sorted(expected_ready)))
            self.assertEqual(
                await tournament_workflow.deadlock_ready_user_ids_for_round(
                    session, tournament_id=tournament_id, round_id=other_round.id
                ),
                (users[1],),
            )
            other_players = await tournament_workflow.deadlock_ready_player_rows_for_assignment(
                session, tournament_id=tournament_id, source_ready_round_id=other_round.id,
                exclude_user_ids=[],
            )
            self.assertEqual([row["user_id"] for row in other_players], [users[1]])

            # Missing game data and an active commitment affect availability,
            # while released commitments and absent display profiles do not.
            available = tournament_workflow._available_assignment_players(tournament_id, round_id)
            players = (await session.execute(
                available.add_columns(DeadlockProfile.captain_priority, PlayerProfile.captain_team_name)
                .order_by(User.id)
            )).mappings().all()
            expected_players = expected_ready - {users[5], users[7]}
            self.assertEqual([row["user_id"] for row in players], sorted(expected_players))
            by_id = {row["user_id"]: row for row in players}
            self.assertEqual(by_id[users[0]]["username"], "Captain")
            self.assertEqual(by_id[users[0]]["captain_team_name"], "Orbit")
            self.assertEqual(by_id[users[6]]["username"], "Team player 6")
            self.assertIsNone(by_id[users[6]]["captain_team_name"])
            self.assertEqual(by_id[users[8]]["captain_priority"], "yes")
            self.assertIsNone(by_id[users[64]]["captain_priority"])
            for excluded in ([], [users[0], users[6]]):
                direct = await tournament_workflow.deadlock_ready_player_rows_for_assignment(
                    session, tournament_id=tournament_id, source_ready_round_id=round_id,
                    exclude_user_ids=excluded,
                )
                self.assertCountEqual(
                    [row["user_id"] for row in direct], expected_players - set(excluded)
                )
                self.assertEqual(next(row for row in direct if row["user_id"] == users[8]), {
                    "user_id": users[8], "username": "Player 8", "rank": "Eternus",
                    "subrank": 6, "playtime": "1501-2000", "pool": ["Abrams", "Kelvin", "Seven"],
                    "roles": ["Carry", "Semi-Carry", "Support", "Semi-Support"],
                })
            await session.rollback()

    async def _check_concurrent_locks(self) -> None:
        fixtures = [await self._published_wave(key) for key in ("a", "b")]
        await self._check_assignment_eligibility(fixtures)
        await self._check_commitment_guard(fixtures)
        barrier = asyncio.Barrier(2)
        async with asyncio.timeout(90), asyncio.TaskGroup() as group:
            for fixture in fixtures:
                group.create_task(self._check_handoff(fixture, barrier))

    async def _check_commitment_guard(self, fixtures) -> None:
        tournament_id, run_id, users = await self._seed_materialized_run()
        now = datetime.now(UTC)
        async with session_factory()() as session:
            tournament = await session.get(Tournament, tournament_id, with_for_update=True)
            run = await session.get(TournamentDeadlockAssignmentRun, run_id, with_for_update=True)
            await player_commitments.lock_commitment_users(session, users)

            async def check(overlaps, *, other_only=False):
                await session.flush()
                for arm, statement in _assignment_guards(run, other_only=other_only).items():
                    count, conflict = (await session.execute(statement)).one()
                    self.assertEqual(count, 7, arm)
                    self.assertEqual(conflict, overlaps if arm == "outer" else bool(overlaps), arm)

            # Empty rosters cannot match any commitment or insert a row.
            missing = SimpleNamespace(id=new_uuid(), tournament_id=tournament_id)
            for statement in _assignment_guards(missing).values():
                self.assertEqual((await session.execute(statement)).one(), (0, False))
            empty = player_commitments._assignment_activation(missing, activated_at=now, member_count=0)
            self.assertEqual((await session.execute(empty)).one(), (0, False, 0))

            arms = assignment_activation_statements(run, activated_at=now, member_count=7)
            self.assertEqual(set(arms), {"baseline", "fused"})
            for arm, statements in arms.items():
                with self.subTest(activation=arm):
                    savepoint = await session.begin_nested()
                    if arm == "baseline":
                        guard, count = statements
                        self.assertEqual((await session.execute(guard)).one(), (7, False))
                        self.assertEqual((await session.execute(count)).one(), (7,))
                    else:
                        (fused,) = statements
                        self.assertEqual((await session.execute(fused)).one(), (7, False, 7))
                    await check(7)
                    await savepoint.rollback()
                    await check(0)

            with self.assertRaisesRegex(TournamentWorkflowError, "does not match"):
                await activate_materialized_assignment(
                    session, run_row=run, activated_at=now, member_count=6,
                )
            await check(0)

            # Two one-day commitments for one member on January 2 and 4 in
            # Moscow. Both overlap an unscheduled tournament.
            for (cup, source, _, _), day in zip(fixtures, (1, 3), strict=True):
                await session.execute(update(Tournament).where(Tournament.id == cup).values(
                    starts_at=datetime(2034, 1, day, 21, tzinfo=UTC),
                ))
                session.add(PlayerTournamentCommitment(
                    tournament_id=cup, assignment_run_id=source, user_id=users[0],
                    team_id="1", team_name="Other", activated_at=now,
                ))
            await check(2)
            tournament.starts_at = datetime(2034, 1, 2, 21, tzinfo=UTC)
            await check(0)
            tournament.ends_on = date(2034, 1, 4)
            await check(1)
            with self.assertRaises(player_commitments.PlayerCommitmentConflict):
                await activate_materialized_assignment(
                    session, run_row=run, activated_at=now, member_count=7,
                )
            await player_commitments.release_active_commitments(
                session, tournament_id=fixtures[1][0], released_at=now,
                release_reason="team_eliminated",
            )
            await check(0)

            # Only the synthetic diagnostic may ignore this partial roster.
            session.add(PlayerTournamentCommitment(
                tournament_id=tournament_id, assignment_run_id=run_id, user_id=users[0],
                team_id="1", team_name="The Normalized Five", activated_at=now,
            ))
            await check(0, other_only=True)
            await check(1)
            self.assertEqual((await session.execute(arms["fused"][0])).one(), (7, True, 0))
            await check(1)
            self.assertEqual(await activate_materialized_assignment(
                session, run_row=run, activated_at=now, member_count=7,
            ), 6)
            await check(7)
            await session.rollback()

    async def _check_handoff(self, fixture, barrier: asyncio.Barrier) -> None:
        tournament_id, run_id, users, expected = fixture
        now = datetime.now(UTC)
        async with session_factory()() as session:
            tournament = await session.get(Tournament, tournament_id)
            run = await session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertEqual((run.status, tournament.bracket_revision), ("published", 0))
            generation = tournament.profile_access_generation
            await barrier.wait()
            loaded = []

            def record_member_load(_session, instance):
                if isinstance(instance, TournamentTeamMember):
                    loaded.append(instance.id)

            event.listen(session.sync_session, "loaded_as_persistent", record_member_load)
            try:
                async with _capture_roster_sql(session) as statements:
                    outcome = await finalize_deadlock_assignment_with_commitments(
                        session, tournament=tournament, run_row=run, actor_user_id=users[0], now=now
                    )
            finally:
                event.remove(session.sync_session, "loaded_as_persistent", record_member_load)
            await session.flush()
            await barrier.wait()
            self.assertEqual(loaded, [])
            locks = [
                sql for sql, _, _ in statements
                if "from platform.tournament_team_members " in sql and sql.endswith("for update")
            ]
            self.assertEqual(len(locks), 1)
            self.assertIn(
                "order by platform.tournament_team_members.team_id asc, "
                "platform.tournament_team_members.slot_number asc for update",
                locks[0],
            )
            self.assertNotIn("tournament_team_members.created_at", locks[0])
            self.assertEqual(outcome, (False, ()))
            self.assertEqual((run.status, tournament.bracket_revision), ("locked", 1))
            self.assertEqual(await session.scalar(select(Tournament.profile_access_generation).where(
                Tournament.id == tournament_id
            )), generation)
            commitments = (await session.execute(select(
                PlayerTournamentCommitment.user_id, PlayerTournamentCommitment.team_id,
                PlayerTournamentCommitment.team_name, PlayerTournamentCommitment.assignment_run_id,
                PlayerTournamentCommitment.activated_at,
            ).where(
                PlayerTournamentCommitment.tournament_id == tournament_id,
                PlayerTournamentCommitment.released_at.is_(None),
            ))).all()
            self.assertEqual(len(commitments), 448)
            self.assertCountEqual(commitments, [(*member, run_id, now) for member in expected])
            matches = (await session.scalars(
                select(TournamentMatch).where(TournamentMatch.tournament_id == tournament_id)
            )).all()
            self.assertEqual(len(matches), 63)
            sources = {team_key for _, team_key, _ in expected}
            for number, size in enumerate((32, 16, 8, 4, 2, 1), start=1):
                current = [match for match in matches if match.round_number == number]
                self.assertEqual(len(current), size)
                slots = [
                    (match.home_team_id, match.away_team_id) if number == 1
                    else (match.home_source_match_id, match.away_source_match_id)
                    for match in current
                ]
                self.assertCountEqual([slot for pair in slots for slot in pair], sources)
                sources = {match.id for match in current}
            await session.rollback()

    async def _check_published_roster_handoff(self) -> None:
        tournament_id, run_id, user_ids = await self._seed_materialized_run(generate=True)
        # Each fallback rolls back to the same published roster. Commit the
        # unchanged handoff last, then repeat it from an independent session.
        for case in ("team", "member", "partial", "wrong_run", "legacy", "stale", "slot", "fresh", "repeat"):
            with self.subTest(case=case):
                async with session_factory()() as db_session:
                    tournament = await db_session.get(Tournament, tournament_id)
                    run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
                    self.assertEqual(run_row.status, "locked" if case == "repeat" else "published")
                    generation = tournament.profile_access_generation
                    teams, members = await load_tournament_team_state(
                        db_session, tournament_id=tournament_id
                    )
                    self.assertEqual((len(teams), len(members)), (2, 14))
                    team_ids = {team.id for team in teams}
                    member_ids = {member.id for member in members}
                    strengths = {team.team_key: team.starter_strength for team in teams}
                    ranks = {member.user_id: member.rank for member in members}
                    if case == "team":
                        teams[0].starter_strength += 0.001
                    elif case == "member":
                        # Keep a stale ORM object in the identity map.
                        await db_session.execute(
                            update(TournamentTeamMember)
                            .where(TournamentTeamMember.id == members[-1].id)
                            .values(rank="Changed")
                            .execution_options(synchronize_session=False)
                        )
                    elif case == "partial":
                        await db_session.delete(members[-1])
                    elif case == "wrong_run":
                        old_run = TournamentDeadlockAssignmentRun(
                            tournament_id=tournament_id,
                            source_captain_round_id=run_row.source_captain_round_id,
                            source_ready_round_id=run_row.source_ready_round_id,
                            status="superseded",
                            summary_text="Old roster",
                        )
                        db_session.add(old_run)
                        await db_session.flush()
                        teams[0].source_assignment_run_id = old_run.id
                        await db_session.flush()
                        with self.assertRaisesRegex(TournamentWorkflowError, "does not match"):
                            await activate_materialized_assignment(
                                db_session, run_row=run_row, activated_at=datetime.now(UTC),
                                member_count=len(members),
                            )
                    elif case == "legacy":
                        snapshot = dict(run_row.result_snapshot)
                        snapshot.pop("input_fingerprint")
                        run_row.result_snapshot = snapshot
                    elif case == "stale":
                        profile = await db_session.get(DeadlockProfile, user_ids[-1])
                        profile.pool = ["Abrams", "Kelvin"]
                    elif case == "slot":
                        slot = await db_session.scalar(
                            select(DeadlockDreamSlot).where(DeadlockDreamSlot.user_id == user_ids[0])
                        )
                        await db_session.execute(
                            update(DeadlockDreamSlot)
                            .where(DeadlockDreamSlot.id == slot.id)
                            .values(desired_heroes=["Kelvin"])
                            .execution_options(synchronize_session=False)
                        )
                        self.assertEqual(slot.desired_heroes, ["Abrams"])

                    now = datetime.now(UTC)
                    async with _capture_roster_sql(db_session) as statements:
                        rebalanced, _ = await finalize_deadlock_assignment_with_commitments(
                            db_session,
                            tournament=tournament,
                            run_row=run_row,
                            actor_user_id=user_ids[0],
                            now=now,
                        )
                    self.assertEqual(rebalanced, case in {"stale", "slot"})
                    if case == "fresh":
                        self._assert_first_lock_sql(statements)
                        responded = await db_session.scalars(
                            select(TournamentDeadlockCaptainEntry.responded_at).where(
                                TournamentDeadlockCaptainEntry.round_id == run_row.source_captain_round_id,
                                TournamentDeadlockCaptainEntry.state == "assigned",
                            )
                        )
                        self.assertEqual(responded.all(), [now, now])
                    self.assertEqual((run_row.status, tournament.bracket_revision), ("locked", 1))
                    locked, roster = await load_tournament_team_state(
                        db_session, tournament_id=tournament_id
                    )
                    self.assertEqual({row.source_assignment_run_id for row in locked}, {run_id})
                    self.assertEqual({row.team_key: row.starter_strength for row in locked}, strengths)
                    self.assertEqual({row.user_id: row.rank for row in roster}, ranks)
                    if case == "fresh":
                        by_id = {team.id: team for team in locked}
                        committed = await db_session.execute(
                            select(
                                PlayerTournamentCommitment.user_id,
                                PlayerTournamentCommitment.team_id,
                                PlayerTournamentCommitment.team_name,
                                PlayerTournamentCommitment.activated_at,
                            ).where(PlayerTournamentCommitment.assignment_run_id == run_id)
                        )
                        self.assertCountEqual(
                            committed.all(),
                            [
                                (row.user_id, by_id[row.team_id].team_key, by_id[row.team_id].name, now)
                                for row in roster
                            ],
                        )
                        self.assertEqual(
                            await activate_materialized_assignment(
                                db_session, run_row=run_row, activated_at=now,
                                member_count=len(roster),
                            ),
                            0,
                        )
                    current_generation = await db_session.scalar(
                        select(Tournament.profile_access_generation).where(Tournament.id == tournament_id)
                    )
                    if case in {"fresh", "repeat"}:
                        self.assertEqual(current_generation, generation)
                        self.assertEqual({row.id for row in locked}, team_ids)
                        self.assertEqual({row.id for row in roster}, member_ids)
                        await db_session.commit()
                    else:
                        self.assertGreater(current_generation, generation)
                        self.assertTrue(team_ids.isdisjoint(row.id for row in locked))
                        self.assertTrue(member_ids.isdisjoint(row.id for row in roster))
                        await db_session.rollback()

        async with session_factory()() as db_session:
            committed = await db_session.scalars(
                select(PlayerTournamentCommitment.user_id).where(
                    PlayerTournamentCommitment.assignment_run_id == run_id,
                    PlayerTournamentCommitment.released_at.is_(None),
                )
            )
            self.assertCountEqual(committed.all(), user_ids)
            self.assertEqual(
                await db_session.scalar(
                    select(func.count()).select_from(TournamentMatch).where(
                        TournamentMatch.tournament_id == tournament_id
                    )
                ),
                1,
            )

    def _assert_first_lock_sql(self, statements) -> None:
        self.assertEqual(sum("platform.deadlock_profiles" in sql for sql, _, _ in statements), 1)
        self.assertEqual(sum("from platform.tournament_teams " in sql for sql, _, _ in statements), 1)
        captain_updates = [
            many for sql, _, many in statements
            if sql.startswith("update platform.tournament_deadlock_captain_entries ")
        ]
        self.assertEqual(captain_updates, [False])
        activation = [
            (sql, binds) for sql, binds, _ in statements
            if "insert into platform.player_tournament_commitments " in sql
        ]
        self.assertEqual(len(activation), 1)
        sql, binds = activation[0]
        self.assertEqual(sql.count("from platform.tournament_team_members"), 1)
        self.assertIn("intersect", sql)
        self.assertFalse(any(
            "from platform.player_tournament_commitments" in query and "count(distinct(" in query
            for query, _, _ in statements if query != sql
        ))
        self.assertIn("gen_random_uuid()", sql)
        self.assertLessEqual(binds, 4)

    async def test_invalid_materialization_rolls_back_as_one_transaction(self) -> None:
        tournament_id, run_id, users = await self._seed_materialized_run()

        async with session_factory()() as db_session:
            current_run = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            tournament = await db_session.get(Tournament, tournament_id)
            self.assertIsNotNone(current_run)
            self.assertIsNotNone(tournament)
            generation = tournament.profile_access_generation
            current_run.status = "superseded"
            await db_session.commit()

            bad_run = TournamentDeadlockAssignmentRun(
                tournament_id=tournament_id,
                source_captain_round_id=current_run.source_captain_round_id,
                source_ready_round_id=current_run.source_ready_round_id,
                created_by_user_id=current_run.created_by_user_id,
                status="published",
                published_at=datetime.now(UTC),
                published_by_user_id=current_run.created_by_user_id,
                summary_text="Invalid normalized team fixture.",
                result_snapshot={
                    "teams": [
                        {
                            "team_id": "1",
                            "team_name": "Should Not Commit",
                            "captain": {"user_id": new_uuid()},
                            "starter_slots": [],
                            "reserve_slot": None,
                        }
                    ]
                },
                candidate_pool_user_ids=[],
                leftover_user_ids=[],
            )
            db_session.add(bad_run)
            await db_session.flush()
            with self.assertRaises(TournamentTeamMaterializationError):
                await materialize_assignment_run_teams(
                    db_session,
                    tournament=tournament,
                    run_row=bad_run,
                    now=datetime.now(UTC),
                )
            await db_session.rollback()

            # A valid captain lets the team flush succeed. The missing reserve
            # must fail the member INSERT and roll back both that flush and the
            # preceding deletion of the original seven members.
            tournament = await db_session.get(Tournament, tournament_id)
            bad_run.result_snapshot = {"teams": [{
                "team_id": "1", "captain": {"user_id": users[0]},
                "reserve_slot": {"assigned_player": {"user_id": new_uuid()}},
            }]}
            db_session.add(bad_run)
            await db_session.flush()
            with self.assertRaisesRegex(TournamentTeamMaterializationError, "invalid roster"):
                await materialize_assignment_run_teams(
                    db_session, tournament=tournament, run_row=bad_run,
                )
            await db_session.rollback()
            self.assertEqual(await db_session.scalar(select(Tournament.profile_access_generation).where(
                Tournament.id == tournament_id
            )), generation)

            teams, members = await load_tournament_team_state(
                db_session,
                tournament_id=tournament_id,
                include_members=True,
            )
            self.assertEqual([(team.team_key, team.name) for team in teams], [("1", "The Normalized Five")])
            self.assertEqual(len(members), 7)

    async def test_database_rejects_duplicate_slot_and_cross_team_user(self) -> None:
        tournament_id, run_id, user_ids = await self._seed_materialized_run()

        async with session_factory()() as db_session:
            team = await db_session.scalar(
                select(TournamentTeam).where(
                    TournamentTeam.tournament_id == tournament_id,
                    TournamentTeam.team_key == "1",
                )
            )
            run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertIsNotNone(team)
            self.assertIsNotNone(run_row)
            spare_user = User(
                email=f"{self.prefix}-spare@example.com",
                display_name="Spare player",
            )
            db_session.add(spare_user)
            await db_session.flush()
            db_session.add(
                TournamentTeamMember(
                    tournament_id=tournament_id,
                    team_id=team.id,
                    user_id=spare_user.id,
                    slot_number=1,
                    roster_role="starter",
                    strength=1.0,
                )
            )
            with self.assertRaises(IntegrityError):
                await db_session.flush()
            await db_session.rollback()

            second_team = TournamentTeam(
                tournament_id=tournament_id,
                source_assignment_run_id=run_id,
                team_key="2",
                name="Second team",
                starter_strength=0.0,
                starter_average_strength=0.0,
            )
            db_session.add(second_team)
            await db_session.commit()
            db_session.add(
                TournamentTeamMember(
                    tournament_id=tournament_id,
                    team_id=second_team.id,
                    user_id=user_ids[0],
                    slot_number=0,
                    roster_role="captain",
                    strength=1.0,
                )
            )
            with self.assertRaises(IntegrityError):
                await db_session.flush()
            await db_session.rollback()

            self.assertEqual(
                await db_session.scalar(
                    select(func.count()).select_from(TournamentTeamMember).where(
                        TournamentTeamMember.tournament_id == tournament_id
                    )
                ),
                7,
            )

    def test_schema_defines_roster_invariants_and_migration_backfill(self) -> None:
        team_constraint_names = {
            constraint.name for constraint in TournamentTeam.__table__.constraints
        }
        member_constraint_names = {
            constraint.name for constraint in TournamentTeamMember.__table__.constraints
        }
        self.assertIn("uq_tournament_teams_tournament_team_key", team_constraint_names)
        self.assertIn("uq_tournament_team_members_team_slot", member_constraint_names)
        self.assertIn("uq_tournament_team_members_tournament_user", member_constraint_names)
        self.assertTrue(
            any(name.endswith("roster_role_slot_consistent") for name in member_constraint_names)
        )
        captain_index = next(
            index
            for index in TournamentTeamMember.__table__.indexes
            if index.name == "uq_tournament_team_members_team_captain"
        )
        self.assertTrue(captain_index.unique)
        self.assertIn("roster_role = 'captain'", str(captain_index.dialect_options["postgresql"]["where"]))

        migration = (
            Path(__file__).resolve().parents[1]
            / "alembic"
            / "versions"
            / "20260831_0049_tournament_teams.py"
        ).read_text(encoding="utf-8")
        self.assertIn("WHERE run.status IN ('published', 'locked')", migration)
        self.assertIn("jsonb_array_elements", migration)
        self.assertIn("INSERT INTO platform.tournament_teams", migration)
        self.assertIn("INSERT INTO platform.tournament_team_members", migration)


if __name__ == "__main__":
    unittest.main()
