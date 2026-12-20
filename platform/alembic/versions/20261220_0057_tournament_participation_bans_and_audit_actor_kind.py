"""Add reversible tournament participation bans and audit actor provenance.

Revision ID: 20261220_0057
Revises: 20261115_0056
Create Date: 2026-12-20 00:00:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20261220_0057"
down_revision = "20261115_0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("tournament_ban_reason", sa.Text(), nullable=True),
        schema="platform",
    )
    op.add_column(
        "users",
        sa.Column("tournament_banned_at", sa.DateTime(timezone=True), nullable=True),
        schema="platform",
    )
    op.add_column(
        "users",
        sa.Column("tournament_banned_by_user_id", sa.String(length=36), nullable=True),
        schema="platform",
    )
    op.create_foreign_key(
        "fk_users_tournament_banned_by_user_id_users",
        "users",
        "users",
        ["tournament_banned_by_user_id"],
        ["id"],
        source_schema="platform",
        referent_schema="platform",
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_users_tournament_banned_by_user_id",
        "users",
        ["tournament_banned_by_user_id"],
        unique=False,
        schema="platform",
    )
    op.create_check_constraint(
        "ck_users_tournament_ban_fields_consistent",
        "users",
        "(tournament_ban_reason IS NULL) = (tournament_banned_at IS NULL)",
        schema="platform",
    )

    # Existing NULL actor IDs are intentionally left unclassified. Historical
    # rows cannot distinguish a deleted actor from an anonymous/system event.
    op.add_column(
        "audit_logs",
        sa.Column("actor_kind", sa.String(length=16), nullable=True),
        schema="platform",
    )
    op.create_check_constraint(
        "ck_audit_logs_actor_kind_allowed",
        "audit_logs",
        "actor_kind IS NULL OR actor_kind IN ('user', 'system', 'deleted_user')",
        schema="platform",
    )


def downgrade() -> None:
    raise RuntimeError(
        "Tournament participation bans and audit actor provenance are not safely reversible."
    )
