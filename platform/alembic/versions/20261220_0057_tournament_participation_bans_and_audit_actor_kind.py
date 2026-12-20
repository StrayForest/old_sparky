"""Add reversible tournament participation bans and audit actor provenance.

Revision ID: 20261220_0057
Revises: 20261115_0056
Create Date: 2026-12-20 00:00:00.000000
"""

from __future__ import annotations

import warnings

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
    has_state = op.get_bind().execute(
        sa.text(
            """
            SELECT
                EXISTS (
                    SELECT 1
                    FROM platform.users
                    WHERE tournament_ban_reason IS NOT NULL
                       OR tournament_banned_at IS NOT NULL
                       OR tournament_banned_by_user_id IS NOT NULL
                ) AS has_ban_state,
                EXISTS (
                    SELECT 1
                    FROM platform.audit_logs
                    WHERE actor_kind IS NOT NULL
                ) AS has_actor_provenance
            """
        )
    ).mappings().one()
    if has_state["has_ban_state"] or has_state["has_actor_provenance"]:
        warnings.warn(
            "Downgrading 20261220_0057 discards tournament participation ban "
            "state and/or audit actor provenance. Production application rollback "
            "must never run this Alembic downgrade.",
            RuntimeWarning,
            stacklevel=2,
        )

    op.drop_constraint(
        "ck_audit_logs_actor_kind_allowed",
        "audit_logs",
        schema="platform",
        type_="check",
    )
    op.drop_column("audit_logs", "actor_kind", schema="platform")
    op.drop_constraint(
        "ck_users_tournament_ban_fields_consistent",
        "users",
        schema="platform",
        type_="check",
    )
    op.drop_index(
        "ix_users_tournament_banned_by_user_id",
        table_name="users",
        schema="platform",
    )
    op.drop_constraint(
        "fk_users_tournament_banned_by_user_id_users",
        "users",
        schema="platform",
        type_="foreignkey",
    )
    op.drop_column("users", "tournament_banned_by_user_id", schema="platform")
    op.drop_column("users", "tournament_banned_at", schema="platform")
    op.drop_column("users", "tournament_ban_reason", schema="platform")
