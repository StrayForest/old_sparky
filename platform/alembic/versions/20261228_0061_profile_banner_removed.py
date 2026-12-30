"""Remember explicit removal of a player's default or uploaded banner."""

from alembic import op
import sqlalchemy as sa


revision = "20261228_0061"
down_revision = "20261228_0060"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "player_profiles",
        sa.Column("banner_removed", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema="platform",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM platform.player_profiles WHERE banner_removed) THEN
            RAISE EXCEPTION 'Profile banner preferences are in use';
          END IF;
        END;
        $$
        """
    )
    op.drop_column("player_profiles", "banner_removed", schema="platform")
