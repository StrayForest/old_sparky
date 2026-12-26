"""Batch profile generation writes for roster inserts and deletes.

Each member still advances the generation in the writer's transaction. Keep
the 0054 row trigger for updates so moves can compare both identities and
ignore changes outside the authorization inputs.
"""

from __future__ import annotations

from alembic import op


revision = "20261223_0058"
down_revision = "20261220_0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION platform.bump_roster_profile_generation()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $function$
        DECLARE
          batch record;
        BEGIN
          IF TG_RELID <> 'platform.tournament_team_members'::regclass
             OR TG_WHEN <> 'AFTER' OR TG_LEVEL <> 'STATEMENT'
             OR NOT (
               (TG_OP = 'INSERT' AND TG_NAME = 'trg_roster_generation_insert')
               OR (TG_OP = 'DELETE' AND TG_NAME = 'trg_roster_generation_delete')
             ) THEN
            RAISE EXCEPTION 'Unexpected roster generation trigger binding';
          END IF;

          -- The transition relation contains only rows this operation changed.
          -- Issue atomic increments in tournament lock order, even for cascades.
          FOR batch IN
            SELECT tournament_id, count(*) AS delta
            FROM changed_roster_members
            GROUP BY tournament_id
            ORDER BY tournament_id
          LOOP
            UPDATE platform.tournaments
            SET profile_access_generation = profile_access_generation + batch.delta
            WHERE id = batch.tournament_id;
          END LOOP;
          RETURN NULL;
        END;
        $function$
        """
    )
    op.execute("REVOKE ALL ON FUNCTION platform.bump_roster_profile_generation() FROM PUBLIC")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION platform.keep_tournament_profile_generation_monotonic()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY INVOKER
        SET search_path = pg_catalog, pg_temp
        AS $function$
        BEGIN
          IF NEW.profile_access_generation IS NOT DISTINCT FROM OLD.profile_access_generation THEN
            RETURN NEW;
          END IF;

          -- Check the invoking role before accepting a multi-row delta. A
          -- caller's own nested trigger must not be able to skip generations.
          IF NEW.profile_access_generation > OLD.profile_access_generation + 1
             AND pg_trigger_depth() > 1 THEN
            IF CURRENT_USER = (
              SELECT pg_get_userbyid(proowner) FROM pg_proc
              WHERE oid = 'platform.bump_roster_profile_generation()'::regprocedure
            ) THEN
              RETURN NEW;
            END IF;
          END IF;

          NEW.profile_access_generation := OLD.profile_access_generation + 1;
          RETURN NEW;
        END;
        $function$
        """
    )
    op.execute(
        """
        CREATE OR REPLACE TRIGGER trg_tournament_team_members_profile_access_generation
        AFTER UPDATE OF tournament_id, user_id ON platform.tournament_team_members
        FOR EACH ROW
        EXECUTE FUNCTION platform.bump_tournament_profile_generation_from_child()
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_roster_generation_insert
        AFTER INSERT ON platform.tournament_team_members
        REFERENCING NEW TABLE AS changed_roster_members
        FOR EACH STATEMENT
        EXECUTE FUNCTION platform.bump_roster_profile_generation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_roster_generation_delete
        AFTER DELETE ON platform.tournament_team_members
        REFERENCING OLD TABLE AS changed_roster_members
        FOR EACH STATEMENT
        EXECUTE FUNCTION platform.bump_roster_profile_generation()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_roster_generation_delete ON platform.tournament_team_members")
    op.execute("DROP TRIGGER trg_roster_generation_insert ON platform.tournament_team_members")
    op.execute(
        """
        CREATE OR REPLACE TRIGGER trg_tournament_team_members_profile_access_generation
        AFTER INSERT OR DELETE OR UPDATE OF tournament_id, user_id
        ON platform.tournament_team_members
        FOR EACH ROW
        EXECUTE FUNCTION platform.bump_tournament_profile_generation_from_child()
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION platform.keep_tournament_profile_generation_monotonic()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, platform
        AS $function$
        BEGIN
          IF NEW.profile_access_generation IS DISTINCT FROM OLD.profile_access_generation THEN
            NEW.profile_access_generation := OLD.profile_access_generation + 1;
          END IF;
          RETURN NEW;
        END;
        $function$
        """
    )
    op.execute("DROP FUNCTION platform.bump_roster_profile_generation()")
