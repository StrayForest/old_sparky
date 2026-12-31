"""Separate semifinal format and inherited round schedules."""

from alembic import op
import sqlalchemy as sa


revision = "20261231_0062"
down_revision = "20261228_0061"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NULL keeps the pre-upgrade rule for every existing tournament and for
    # tournaments created by the previous application during rollback.
    op.add_column(
        "tournaments", sa.Column("semifinal_format", sa.String(20)), schema="platform"
    )
    op.create_check_constraint(
        "semifinal_format_allowed",
        "tournaments",
        "semifinal_format IN ('bo1', 'bo3', 'bo5')",
        schema="platform",
    )
    op.add_column(
        "tournament_matches",
        sa.Column("round_scheduled_at", sa.DateTime(timezone=True)),
        schema="platform",
    )
    op.add_column(
        "tournament_matches",
        sa.Column("schedule_override", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema="platform",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM platform.tournaments WHERE semifinal_format <> match_format)
             OR EXISTS (
               SELECT 1 FROM platform.tournament_matches
               WHERE round_scheduled_at IS NOT NULL OR (schedule_override AND scheduled_at IS NULL)
             )
          THEN
            RAISE EXCEPTION 'Independent bracket formats or round schedules are in use';
          END IF;
        END;
        $$
        """
    )
    op.drop_column("tournament_matches", "schedule_override", schema="platform")
    op.drop_column("tournament_matches", "round_scheduled_at", schema="platform")
    op.drop_column("tournaments", "semifinal_format", schema="platform")
