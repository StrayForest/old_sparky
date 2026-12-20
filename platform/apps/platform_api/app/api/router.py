from fastapi import APIRouter

from apps.platform_api.app.api.routes import (
    admin,
    admin_tournament_participants,
    admin_user_delete,
    admin_tournament_tests,
    audit,
    auth,
    auth_identities,
    content,
    health,
    media,
    profile_workspace,
    profiles,
    registration,
    security_reports,
    stats,
    tournament_participants,
    tournaments,
    users,
)

api_router = APIRouter()
api_router.include_router(
    tournaments.ready_vote_router,
    prefix="/tournaments",
    tags=["tournaments"],
)
api_router.include_router(health.router, prefix="/health", tags=["health"])
# Registration owns POST /auth/register while the remaining authentication
# routes stay in their established module.
api_router.include_router(registration.router, prefix="/auth", tags=["auth"])
api_router.include_router(auth.router, prefix="/auth", tags=["auth"])
api_router.include_router(auth_identities.router, prefix="/auth", tags=["auth"])
api_router.include_router(users.router, prefix="/users", tags=["users"])
api_router.include_router(profiles.router, prefix="/profiles", tags=["profiles"])
api_router.include_router(profile_workspace.router, prefix="/profiles", tags=["profiles"])
api_router.include_router(media.router, prefix="/media", tags=["media"])
api_router.include_router(
    tournaments.router,
    prefix="/tournaments",
    tags=["tournaments"],
)
api_router.include_router(
    tournament_participants.router,
    prefix="/tournaments",
    tags=["tournaments"],
)
api_router.include_router(stats.router, prefix="/stats", tags=["stats"])
api_router.include_router(admin.router, prefix="/admin", tags=["admin"])
api_router.include_router(admin_tournament_tests.router, prefix="/admin", tags=["admin"])
api_router.include_router(admin_tournament_participants.router, prefix="/admin", tags=["admin"])
api_router.include_router(admin_user_delete.router, prefix="/admin", tags=["admin"])
api_router.include_router(audit.router, prefix="/audit", tags=["audit"])
api_router.include_router(content.router, prefix="/content", tags=["content"])
api_router.include_router(security_reports.router, prefix="/security", tags=["security"])
