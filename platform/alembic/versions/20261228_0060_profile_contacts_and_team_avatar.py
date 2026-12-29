"""Add profile contact visibility and an independent captain avatar."""

from alembic import op


revision = "20261228_0060"
down_revision = "20261226_0059"
branch_labels = None
depends_on = None


def _media_constraints(*, team_avatar: bool) -> None:
    profiles = "'profile_avatar', 'profile_banner'"
    if team_avatar:
        profiles += ", 'profile_team_avatar'"
    op.execute(
        f"""
        ALTER TABLE platform.media_assets
          DROP CONSTRAINT ck_media_assets_purpose_allowed,
          DROP CONSTRAINT ck_media_assets_ownership_matches_purpose,
          ADD CONSTRAINT ck_media_assets_purpose_allowed
            CHECK (purpose IN ({profiles}, 'tournament_banner')),
          ADD CONSTRAINT ck_media_assets_ownership_matches_purpose CHECK (
            (purpose IN ({profiles}) AND owner_user_id IS NOT NULL AND tournament_id IS NULL)
            OR (purpose = 'tournament_banner' AND owner_user_id IS NULL AND tournament_id IS NOT NULL)
          )
        """
    )


def upgrade() -> None:
    _media_constraints(team_avatar=True)
    # Older application versions read discord_account directly. Keep that
    # column NULL for anyone who has opted out, even after an app rollback.
    op.execute(
        """
        ALTER TABLE platform.player_profiles
          ADD COLUMN show_discord boolean NOT NULL DEFAULT true,
          ADD COLUMN show_telegram boolean NOT NULL DEFAULT true,
          ADD COLUMN hidden_discord_account varchar(64),
          ADD COLUMN telegram_account varchar(64),
          ADD COLUMN team_avatar_asset_id varchar(36),
          ADD CONSTRAINT ck_player_profiles_discord_visibility CHECK (
            (show_discord AND hidden_discord_account IS NULL)
            OR (NOT show_discord AND discord_account IS NULL)
          ),
          ADD CONSTRAINT fk_player_profiles_team_avatar_asset_id_media_assets
            FOREIGN KEY (team_avatar_asset_id) REFERENCES platform.media_assets (id)
            ON DELETE SET NULL
        """
    )
    op.execute(
        "CREATE INDEX ix_platform_player_profiles_team_avatar_asset_id "
        "ON platform.player_profiles (team_avatar_asset_id)"
    )


def downgrade() -> None:
    # Never discard opt-outs or publish private handles on downgrade. The
    # original media checks also reject any retained team-avatar assets.
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM platform.player_profiles
                     WHERE NOT show_discord OR NOT show_telegram
                        OR telegram_account IS NOT NULL OR team_avatar_asset_id IS NOT NULL)
          THEN
            RAISE EXCEPTION 'Profile contact or team avatar settings are in use';
          END IF;
        END;
        $$
        """
    )
    _media_constraints(team_avatar=False)
    op.execute(
        """
        ALTER TABLE platform.player_profiles
          DROP COLUMN team_avatar_asset_id,
          DROP COLUMN telegram_account,
          DROP COLUMN hidden_discord_account,
          DROP COLUMN show_telegram,
          DROP COLUMN show_discord
        """
    )
