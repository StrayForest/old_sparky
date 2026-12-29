from fastapi import Depends, Header, HTTPException, status

from python_packages.platform_infra.security import AuthenticatedSession, get_authenticated_session


async def get_profile_write_session(
    auth_session: AuthenticatedSession = Depends(get_authenticated_session),
    expected_owner: list[str] | None = Header(default=None, alias="X-Profile-Owner"),
) -> AuthenticatedSession:
    """Reject stale editor writes, including retries after a session change."""
    if expected_owner is not None and expected_owner != [auth_session.user.id]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Profile owner changed. Reload the page before saving.",
        )
    return auth_session
