from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from sqlalchemy import URL, Engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import StaticPool

from apps.platform_api.app.services import (
    tournament_catalog_read_models as catalog_models,
)
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


class TournamentCatalogReadModelTests(PlatformIsolatedAsyncioTestCase):
    async def test_upsert_statement_contains_authoritative_bounded_aggregates(self) -> None:
        db_session = Mock()
        db_session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))

        changed = await catalog_models._upsert_projection(
            db_session,
            tournament_id="tournament-1",
        )

        self.assertEqual(changed, 1)
        statement = db_session.execute.await_args.args[0]
        sql = " ".join(
            str(statement.compile(dialect=postgresql.dialect())).split()
        )
        self.assertIn("INSERT INTO platform.tournament_list_read_models", sql)
        self.assertIn("FROM platform.tournaments", sql)
        self.assertIn("JOIN platform.users", sql)
        self.assertIn("SELECT count(platform.tournament_participants.id)", sql)
        self.assertIn("EXISTS (SELECT platform.tournament_deadlock_assignment_runs.id", sql)
        self.assertIn("ON CONFLICT (id) DO UPDATE", sql)
        self.assertIn("excluded.updated_at >= platform.tournament_list_read_models.updated_at", sql)
        self.assertEqual(
            tuple(catalog_models._projection_source().selected_columns.keys()),
            catalog_models._PROJECTION_COLUMNS,
        )
        for column in catalog_models._PROJECTION_COLUMNS:
            if column != "id":
                self.assertIn(f"{column} = excluded.{column}", sql)
        self.assertIsNotNone(statement._generate_cache_key())
        await self._check_card_compilation()

    async def _check_card_compilation(self) -> None:
        # Exercise Session's DML dispatch as well as the compiler. An ORM
        # bulk insert can drop the SELECT bind even with a valid cache key.
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.description = None
        cursor.rowcount = 1
        dialect = PGDialect_asyncpg(dbapi=PGDialect_asyncpg.import_dbapi())
        engine = Engine(StaticPool(creator=lambda: connection), dialect, URL.create("postgresql+asyncpg"))
        hits = []

        @event.listens_for(engine, "before_cursor_execute")
        def capture_cache_hit(conn, cursor, statement, parameters, context, executemany):
            hits.append(context.cache_hit.name)

        async_engine = AsyncEngine(engine)
        self.addAsyncCleanup(async_engine.dispose)
        async with AsyncSession(async_engine) as session:
            for tournament_id in ("tournament-1", "tournament-2", "tournament-1"):
                changed = await catalog_models._upsert_projection(
                    session, tournament_id=tournament_id,
                )
                self.assertEqual(changed, 1)
                source = catalog_models._projection_source(tournament_id=tournament_id)
                reference = catalog_models._projection_upsert(source).compile(
                    dialect=dialect, compile_kwargs={"render_postcompile": True},
                )
                sql, parameters = cursor.execute.call_args.args
                self.assertEqual(sql, reference.string)
                self.assertEqual(parameters, tuple(reference.params[key] for key in reference.positiontup))
                self.assertIn(tournament_id, parameters)
            self.assertEqual(hits, ["CACHE_MISS", "CACHE_HIT", "CACHE_HIT"])
            await catalog_models._upsert_projection(session, organizer_user_id="organizer")
            sql, parameters = cursor.execute.call_args.args
            self.assertIn("platform.tournaments.organizer_user_id =", sql)
            self.assertIn("organizer", parameters)
            self.assertNotIn("tournament-1", parameters)

    async def test_missing_authoritative_tournament_removes_projection(self) -> None:
        db_session = Mock()
        db_session.scalar = AsyncMock(return_value=None)
        db_session.execute = AsyncMock()
        db_session.commit = AsyncMock()

        changed = await catalog_models.refresh_tournament_list_read_model(
            "tournament-1",
            db_session=db_session,
        )

        self.assertFalse(changed)
        db_session.execute.assert_awaited_once()
        db_session.commit.assert_not_awaited()
        sql = " ".join(
            str(db_session.execute.await_args.args[0].compile(dialect=postgresql.dialect())).split()
        )
        self.assertIn("DELETE FROM platform.tournament_list_read_models", sql)

        # The post-commit hook uses a separate transaction and no existence
        # probe. A missing source contributes zero rows to INSERT ... SELECT.
        owned = AsyncMock()
        owned.__aenter__.return_value = owned
        owned.execute.return_value = SimpleNamespace(rowcount=0)
        with patch.object(catalog_models, "session_factory", return_value=lambda: owned):
            self.assertFalse(await catalog_models.refresh_tournament_list_read_model_after_commit("gone"))
            owned.scalar.assert_not_awaited()
            owned.execute.assert_awaited_once_with(
                catalog_models._CARD_UPSERT, {"catalog_tournament_id": "gone"},
            )
            owned.commit.assert_awaited_once()
            owned.execute.side_effect = RuntimeError("unavailable")
            with patch.object(catalog_models.logger, "exception") as log:
                self.assertFalse(await catalog_models.refresh_tournament_list_read_model_after_commit("other"))
            log.assert_called_once()
            owned.commit.assert_awaited_once()

    async def test_projection_source_can_be_scoped_to_one_organizer(self) -> None:
        statement = catalog_models._projection_source(organizer_user_id="user-1")
        sql = " ".join(
            str(statement.compile(dialect=postgresql.dialect())).split()
        )
        self.assertIn("platform.tournaments.organizer_user_id =", sql)
        self.assertIn("platform.player_profiles", sql)


if __name__ == "__main__":
    unittest.main()
