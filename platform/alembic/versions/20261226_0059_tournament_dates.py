"""Freeze Ready Check inputs and enforce inclusive tournament calendar dates."""

from __future__ import annotations

from alembic import op


revision = "20261226_0059"
down_revision = "20261223_0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE platform.tournament_deadlock_ready_rounds "
        "ADD COLUMN profile_snapshot jsonb"
    )
    # A user deletion cascades through participants even when an exclusion
    # already removed the vote. Retained inactive participant rows keep their
    # frozen record. Skip tournaments that are themselves being deleted.
    op.execute(
        """
        CREATE FUNCTION platform.remove_deleted_ready_profiles()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY INVOKER
        SET search_path = pg_catalog, pg_temp
        AS $function$
        BEGIN
          WITH affected AS (
            SELECT d.tournament_id, array_agg(d.user_id::text) AS user_ids
            FROM removed_participants AS d
            JOIN platform.tournaments AS t ON t.id = d.tournament_id
            GROUP BY d.tournament_id
          )
          UPDATE platform.tournament_deadlock_ready_rounds AS r
             SET profile_snapshot = r.profile_snapshot - affected.user_ids
            FROM affected
           WHERE r.tournament_id = affected.tournament_id
             AND r.profile_snapshot ?| affected.user_ids;
          RETURN NULL;
        END;
        $function$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_remove_deleted_ready_profiles
        AFTER DELETE ON platform.tournament_participants
        REFERENCING OLD TABLE AS removed_participants
        FOR EACH STATEMENT EXECUTE FUNCTION platform.remove_deleted_ready_profiles()
        """
    )
    op.execute("ALTER TABLE platform.tournament_list_read_models ADD COLUMN ends_on date")
    # Missing legacy end dates mean one Moscow calendar day. With neither
    # date, daterange(NULL, NULL) overlaps every event, as before migration.
    op.execute(
        """
        ALTER TABLE platform.tournaments
          ADD COLUMN ends_on date,
          ADD CONSTRAINT ck_tournaments_valid_dates CHECK (
            ends_on IS NULL OR (starts_at IS NOT NULL AND
              ends_on >= (starts_at AT TIME ZONE 'Europe/Moscow')::date)
          ),
          ADD COLUMN commitment_period daterange GENERATED ALWAYS AS (
            daterange((starts_at AT TIME ZONE 'Europe/Moscow')::date,
                      coalesce(ends_on, (starts_at AT TIME ZONE 'Europe/Moscow')::date),
                      '[]')
          ) STORED NOT NULL,
          ADD CONSTRAINT uq_tournaments_commitment_period UNIQUE (id, commitment_period)
        """
    )
    op.execute(
        "ALTER TABLE platform.player_tournament_commitments ADD COLUMN commitment_period daterange"
    )
    op.execute(
        """
        UPDATE platform.player_tournament_commitments AS c
           SET commitment_period = t.commitment_period
          FROM platform.tournaments AS t
         WHERE c.tournament_id = t.id AND c.released_at IS NULL
        """
    )
    # A singleton text range compares exact IDs, including non-UUID fixtures.
    # Both exclusion keys use built-in GiST range_ops, with no btree_gist grant.
    op.execute(
        """
        CREATE TYPE platform.commitment_user_range AS RANGE (
          subtype = pg_catalog.text, collation = pg_catalog."C"
        )
        """
    )
    op.execute(
        """
        ALTER TABLE platform.player_tournament_commitments
          ADD CONSTRAINT ck_player_tournament_commitments_active_period CHECK (
            (released_at IS NULL) = (commitment_period IS NOT NULL)
          ),
          ADD CONSTRAINT fk_player_commitments_tournament_period
            FOREIGN KEY (tournament_id, commitment_period)
            REFERENCES platform.tournaments (id, commitment_period)
            ON UPDATE CASCADE ON DELETE CASCADE,
          ADD CONSTRAINT ex_player_commitments_active_dates EXCLUDE USING gist (
            platform.commitment_user_range(user_id, user_id, '[]') WITH &&,
            commitment_period WITH &&
          ) WHERE (released_at IS NULL)
        """
    )
    # Old writers omit the period on INSERT and only update release state.
    # The FK binds every active period to its parent, including reschedules
    # concurrent with a new commitment. Released history keeps its original
    # tournament_id FK but no longer follows schedule changes.
    op.execute(
        """
        CREATE FUNCTION platform.set_player_commitment_period()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY INVOKER
        SET search_path = pg_catalog, pg_temp
        AS $function$
        BEGIN
          IF NEW.released_at IS NOT NULL THEN
            NEW.commitment_period := NULL;
          ELSIF NEW.commitment_period IS NULL
             OR (TG_OP = 'UPDATE' AND NEW.tournament_id IS DISTINCT FROM OLD.tournament_id) THEN
            -- The batch writer supplies this key in its set-based INSERT.
            -- The FK also checks explicit keys, including on direct SQL writes.
            SELECT commitment_period INTO STRICT NEW.commitment_period
              FROM platform.tournaments WHERE id = NEW.tournament_id FOR KEY SHARE;
          END IF;
          RETURN NEW;
        END;
        $function$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_player_commitment_period
        BEFORE INSERT OR UPDATE OF tournament_id, released_at
        ON platform.player_tournament_commitments
        FOR EACH ROW EXECUTE FUNCTION platform.set_player_commitment_period()
        """
    )
    op.execute("DROP INDEX platform.uq_player_tournament_commitments_active_user")


def downgrade() -> None:
    # Application rollback is forward-schema only. A deliberate downgrade
    # must neither discard frozen profiles/dates nor choose a roster to keep.
    op.execute(
        """
        DO $guard$
        BEGIN
          IF EXISTS (SELECT 1 FROM platform.player_tournament_commitments
                     WHERE released_at IS NULL GROUP BY user_id HAVING count(*) > 1)
             OR EXISTS (SELECT 1 FROM platform.tournaments WHERE ends_on IS NOT NULL)
             OR EXISTS (SELECT 1 FROM platform.tournament_deadlock_ready_rounds
                        WHERE profile_snapshot IS NOT NULL) THEN
            RAISE EXCEPTION 'Cannot downgrade populated tournament dates or ready snapshots';
          END IF;
        END;
        $guard$
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_player_tournament_commitments_active_user "
        "ON platform.player_tournament_commitments (user_id) WHERE released_at IS NULL"
    )
    op.execute(
        "DROP TRIGGER trg_player_commitment_period ON platform.player_tournament_commitments"
    )
    op.execute("DROP FUNCTION platform.set_player_commitment_period()")
    op.execute(
        """
        ALTER TABLE platform.player_tournament_commitments
          DROP CONSTRAINT ex_player_commitments_active_dates,
          DROP CONSTRAINT fk_player_commitments_tournament_period,
          DROP CONSTRAINT ck_player_tournament_commitments_active_period,
          DROP COLUMN commitment_period
        """
    )
    op.execute("DROP TYPE platform.commitment_user_range")
    op.execute(
        """
        ALTER TABLE platform.tournaments
          DROP CONSTRAINT uq_tournaments_commitment_period,
          DROP CONSTRAINT ck_tournaments_valid_dates,
          DROP COLUMN commitment_period,
          DROP COLUMN ends_on
        """
    )
    op.execute("ALTER TABLE platform.tournament_list_read_models DROP COLUMN ends_on")
    op.execute(
        "DROP TRIGGER trg_remove_deleted_ready_profiles ON platform.tournament_participants"
    )
    op.execute("DROP FUNCTION platform.remove_deleted_ready_profiles()")
    op.execute(
        "ALTER TABLE platform.tournament_deadlock_ready_rounds DROP COLUMN profile_snapshot"
    )
