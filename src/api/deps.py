import uuid
from typing import Any, NamedTuple
import jwt
from jwt import PyJWKClient
from fastapi import Depends, HTTPException, status, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from src.config import settings
from src.database import get_db as get_db
from src.models.user import User
from src.models.guest import Guest

security = HTTPBearer()
optional_security = HTTPBearer(auto_error=False)

# Initialize JWK Client helper
def get_jwks_client() -> PyJWKClient | None:
    jwks_url = settings.effective_supabase_jwks_url
    if jwks_url:
        return PyJWKClient(jwks_url)
    return None


def decode_supabase_token(token: str) -> dict[str, Any]:
    unverified_header = jwt.get_unverified_header(token)
    alg = unverified_header.get("alg", "HS256")

    if alg != "HS256":
        client = get_jwks_client()
        if not client:
            raise jwt.PyJWTError(
                f"Token algorithm '{alg}' requires SUPABASE_JWKS_URL or SUPABASE_URL to be set in environment."
            )
        signing_key = client.get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=[alg],
            options={"verify_aud": False},
        )
    else:
        return jwt.decode(
            token,
            settings.SUPABASE_JWT_SECRET,
            algorithms=["HS256"],
            options={"verify_aud": False},
        )




class UploadIdentity:
    def __init__(
        self,
        event_id: uuid.UUID | None = None,
        user_id: uuid.UUID | None = None,
        guest_session_id: uuid.UUID | None = None,
    ):
        self.event_id = event_id
        self.user_id = user_id
        self.guest_session_id = guest_session_id


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    token = credentials.credentials
    try:
        # Decode the Supabase JWT locally
        payload = decode_supabase_token(token)
    except jwt.PyJWTError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Could not validate credentials: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token payload is missing 'sub' claim.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Fetch corresponding user profile from public.users
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User profile not found in public.users.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


async def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_security),
    db: AsyncSession = Depends(get_db),
) -> User | None:
    """The authenticated user, or None for anonymous/invalid credentials (public routes)."""
    if credentials is None:
        return None
    try:
        payload = decode_supabase_token(credentials.credentials)
        user_id = uuid.UUID(str(payload.get("sub")))
    except (jwt.PyJWTError, ValueError):
        return None
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


class Viewer:
    """Who is asking to see an event's content: a logged-in user and/or a guest session."""

    def __init__(
        self,
        user: User | None,
        guest_session_id: uuid.UUID | None,
        guest_event_id: uuid.UUID | None,
    ):
        self.user = user
        self.guest_session_id = guest_session_id
        self.guest_event_id = guest_event_id


async def get_viewer(
    user: User | None = Depends(get_optional_user),
    x_guest_session_id: str | None = Header(None, alias="X-Guest-Session-ID"),
    x_event_id: str | None = Header(None, alias="X-Event-ID"),
) -> Viewer:
    guest_session_id: uuid.UUID | None = None
    guest_event_id: uuid.UUID | None = None
    if x_guest_session_id and x_event_id:
        try:
            guest_session_id = uuid.UUID(x_guest_session_id)
            guest_event_id = uuid.UUID(x_event_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid UUID format in headers.",
            )

    if user is None and guest_session_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Provide a Bearer JWT or guest headers (X-Guest-Session-ID and X-Event-ID).",
        )
    return Viewer(user, guest_session_id, guest_event_id)


class EventAccess(NamedTuple):
    key: str  # stable identifier, usable as a rate-limit key
    guest_session_id: uuid.UUID | None  # None for the host/admin


async def authorize_event_viewer(
    db: AsyncSession, event_id: uuid.UUID, host_id: uuid.UUID | None, viewer: Viewer
) -> EventAccess:
    """Allow the event's host, an admin, or a guest registered for this event.

    Raises 403 otherwise.
    """
    if viewer.user and (viewer.user.id == host_id or viewer.user.role == "admin"):
        return EventAccess(f"user:{viewer.user.id}", None)

    if viewer.guest_session_id and viewer.guest_event_id == event_id:
        result = await db.execute(
            select(Guest.id).where(
                Guest.event_id == event_id,
                Guest.guest_session_id == viewer.guest_session_id,
            )
        )
        if result.scalar_one_or_none() is not None:
            return EventAccess(
                f"guest:{viewer.guest_session_id}", viewer.guest_session_id
            )

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="You do not have access to this event. Join it with its PIN first.",
    )


async def get_upload_identity(
    authorization: str | None = Header(None),
    x_guest_session_id: str | None = Header(None, alias="X-Guest-Session-ID"),
    x_event_id: str | None = Header(None, alias="X-Event-ID"),
    db: AsyncSession = Depends(get_db),
) -> UploadIdentity:
    # 1. Check if standard JWT is provided
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ")[1]
        try:
            payload = decode_supabase_token(token)
            user_id = payload.get("sub")
            if not user_id:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token payload is missing 'sub' claim.",
                )
            result = await db.execute(select(User).where(User.id == user_id))
            user = result.scalar_one_or_none()
            if not user:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User profile not found in public.users.",
                )
            return UploadIdentity(user_id=user.id)
        except jwt.PyJWTError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Could not validate credentials: {str(e)}",
            )

    # 2. Check if Guest Headers are provided
    if x_guest_session_id and x_event_id:
        try:
            guest_session_uuid = uuid.UUID(x_guest_session_id)
            event_uuid = uuid.UUID(x_event_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid UUID format in headers.",
            )

        # Verify guest exists for this event
        guest_result = await db.execute(
            select(Guest).where(
                Guest.event_id == event_uuid,
                Guest.guest_session_id == guest_session_uuid,
            )
        )
        guest = guest_result.scalar_one_or_none()
        if not guest:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Guest session not registered for this event.",
            )

        return UploadIdentity(event_id=event_uuid, guest_session_id=guest_session_uuid)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required. Provide either standard Bearer JWT or guest headers (X-Guest-Session-ID and X-Event-ID).",
    )


async def authorize_identity_for_event(
    db: AsyncSession,
    identity: UploadIdentity,
    event_id: uuid.UUID,
    host_id: uuid.UUID | None,
    detail: str = "Not authorized to access this event.",
) -> None:
    """Allow the event's host, an admin, or a guest registered for this event."""
    if identity.user_id:
        if identity.user_id == host_id:
            return
        role = (
            await db.execute(select(User.role).where(User.id == identity.user_id))
        ).scalar_one_or_none()
        if role == "admin":
            return
    elif identity.guest_session_id and identity.event_id == event_id:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

